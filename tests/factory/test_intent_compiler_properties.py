"""Properties for defects found in the Dec 2-3 Intent Compiler runs and audits.

Each test states one general rule and checks it over generated inputs (fixed seeds), so a
regression anywhere in the input space fails, not only the case that first exposed it.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import random
import re
import subprocess
import threading
import time

import jsonschema
import pytest
import yaml

from jiuwenswarm.factory import intent_compiler as compiler
from tests.factory.test_intent_compiler_invariants import (
    ONTO_DIR,
    PRELOAD,
    REPO_ROOT,
    base_preload_decision,
    discover_ontology_targets,
    load_yaml,
    run_cli,
)

FRONTEND_PAGE = REPO_ROOT / 'jiuwenswarm' / 'channels' / 'web' / 'frontend' / 'src' / 'features' / 'factoryRuns' / 'SoftwareFactoryPage.tsx'
DECISION_SCHEMA = ONTO_DIR / 'compiler' / 'references' / 'decision.schema.json'
ID_PATTERN = re.compile(r'\b(?:N|U)-[a-z0-9]+(?:-[a-z0-9]+)*\b')


def _preload_request() -> str:
    return load_yaml(PRELOAD / 'request.json')['description']


# ---------------------------------------------------------------------------
# Run files: concurrent readers never make a status write fail (WinError 5 on Dec 3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('seed', range(8))
def test_run_file_writes_and_reads_survive_any_interleaving(tmp_path, seed):
    rng = random.Random(seed)
    path = tmp_path / 'status.json'
    written = [{'state': 'pending', 'n': -1}]
    compiler._write(path, written[0])
    errors: list[BaseException] = []
    reads: list[object] = []
    stop = threading.Event()

    def writer(wid: int) -> None:
        try:
            for n in range(rng.randint(5, 15)):
                doc = {'state': rng.choice(['running', 'failed', 'succeeded']), 'writer': wid, 'n': n,
                       'pad': 'x' * rng.randint(0, 4000)}
                written.append(doc)
                compiler._write(path, doc)
        except BaseException as exc:  # noqa: BLE001 - the property is "never raises"
            errors.append(('writer', exc))

    def reader() -> None:
        # Readers going through the run-file API poll without pause.
        while not stop.is_set():
            try:
                text = compiler.read_run_text(path)
                reads.append(json.loads(text) if text is not None else None)
            except BaseException as exc:  # noqa: BLE001
                errors.append(('reader', exc))

    def plain_reader() -> None:
        # A plain open() (no share-delete) held briefly now and then, as an editor or scanner does.
        local = random.Random(seed + 1000)
        while not stop.is_set():
            try:
                with path.open('rb') as handle:
                    handle.read()
                    time.sleep(local.uniform(0, 0.005))
            except OSError:
                pass
            time.sleep(local.uniform(0.002, 0.02))

    readers = [threading.Thread(target=reader) for _ in range(rng.randint(1, 4))]
    readers.append(threading.Thread(target=plain_reader))
    writers = [threading.Thread(target=writer, args=(i,)) for i in range(rng.randint(1, 3))]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()

    assert not errors, errors[:3]
    assert reads and all(r in written for r in reads)
    assert json.loads(compiler.read_run_text(path)) in written
    assert not list(tmp_path.glob('*.tmp'))


# ---------------------------------------------------------------------------
# Failure output: the recorded reason always keeps the final exception line (a25b96)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('seed', range(25))
def test_failure_excerpt_keeps_the_last_line_and_bound(seed):
    rng = random.Random(seed)
    body = '\n'.join(f'  File "<server-path>", line {rng.randint(1, 2000)}, in f{i}'
                     for i in range(rng.randint(0, 400)))
    last = f'{rng.choice(["KeyError", "TypeError", "ValueError"])}: field-{seed}'
    text = f'Traceback (most recent call last):\n{body}\n{last}' if body else last
    limit = rng.randint(200, 3000)
    out = compiler.failure_excerpt(text, limit)
    assert len(out) <= limit
    assert out.endswith(last)
    if len(text) <= limit:
        assert out == text
    else:
        assert out.startswith('Traceback')


@pytest.mark.parametrize('seed', range(3))
def test_grounding_failure_records_its_cause(tmp_path, monkeypatch, seed):
    rng = random.Random(seed)
    cause = f'KeyError: missing-field-{seed}'
    noise = '\n'.join(f'  File "x.py", line {i}, in g' for i in range(rng.randint(50, 600)))
    real = compiler._run_cli

    def fake(args, **kw):
        if args and args[0] == 'ground':
            return subprocess.CompletedProcess(args, 1, '', f'Traceback (most recent call last):\n{noise}\n{cause}\n')
        return real(args, **kw)

    async def invoke(prompt, system):
        raise AssertionError('no model turn after a grounding failure')

    monkeypatch.setattr(compiler, '_run_cli', fake)
    status = asyncio.run(compiler.compile_intent(_preload_request(), tmp_path / 'run', rounds=1, invoke=invoke))
    assert status['state'] == 'failed'
    assert cause in status['error']
    assert cause in (tmp_path / 'run' / 'ground-error.txt').read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# Model turns: any reply sequence ends in bounded calls with a stated reason
# ---------------------------------------------------------------------------

BAD_REPLIES = ['plain text', None, ['text'], 42, {'content': 'x'}, {'text': 7}, {'text': None}]


@pytest.mark.parametrize('reply', BAD_REPLIES, ids=lambda r: type(r).__name__ + ':' + repr(r)[:12])
def test_malformed_adapter_reply_fails_once_naming_the_adapter(tmp_path, reply):
    calls = []

    async def invoke(prompt, system):
        calls.append(prompt)
        return reply

    status = asyncio.run(compiler.compile_intent(_preload_request(), tmp_path / 'run', rounds=3, invoke=invoke))
    assert status['state'] == 'failed'
    assert 'Model adapter returned' in status['error']
    assert len(calls) == 1


def _random_tool_reply(rng: random.Random) -> str:
    kind = rng.choice(['read_doc', 'inspect_types', 'check_digest', 'junk', 'empty'])
    if kind == 'read_doc':
        return f'read_doc: {rng.choice(["doc-x", "../etc", "missing", "doc-preload-note"])}'
    if kind == 'inspect_types':
        return json.dumps({'inspect_types': [rng.choice(['expert-cache', 'no-such-type', 'telemetry'])]})
    if kind == 'check_digest':
        return f'check_digest: {rng.choice(["doc-x", "ds-1"])}'
    if kind == 'junk':
        return rng.choice(['I think we should begin.', '```yaml\nnot: [closed\n```', '{'])
    return ''


@pytest.mark.parametrize('seed', range(6))
def test_any_reply_sequence_terminates_within_the_turn_budget(tmp_path, seed):
    rng = random.Random(seed)
    rounds = rng.randint(1, 2)
    calls = []

    async def invoke(prompt, system):
        calls.append(prompt)
        return {'text': _random_tool_reply(rng)}

    status = asyncio.run(compiler.compile_intent(_preload_request(), tmp_path / 'run', rounds=rounds, invoke=invoke))
    assert status['state'] == 'failed'
    assert status.get('error')
    assert len(calls) <= rounds * (compiler.MAX_TOOL_TURNS_PER_ROUND + 1)


# ---------------------------------------------------------------------------
# Both Planner intake checks control publication of the verified artifact.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('problems,grounding', [([], []), (['invalid contract'], []),
                                                ([], [{'code': 'invalid_grounding'}])])
def test_planner_intake_gates_publication(tmp_path, monkeypatch, problems, grounding):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes
    monkeypatch.setattr(compiler.req, 'problems', lambda doc: problems)
    monkeypatch.setattr(compiler.req, 'grounding_problems', lambda doc, **kw: grounding)
    calls = []

    async def invoke(prompt, system):
        calls.append(prompt)
        return {'text': yaml.safe_dump(base_preload_decision('seam'), sort_keys=False)}

    run_dir = tmp_path / compiler.new_intent_id()
    status = asyncio.run(compiler.compile_intent(_preload_request(), run_dir, slug='seam', rounds=3, invoke=invoke))
    ok = not (problems or grounding)
    assert len(calls) == 1
    assert status['state'] == ('succeeded' if ok else 'failed')
    assert status == json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
    terminal = [ev for ev in compiler.footage.read_footage(run_dir)
                if ev['event'] in {'intent.completed', 'intent.failed'}]
    assert [ev['event'] for ev in terminal] == ['intent.completed' if ok else 'intent.failed']
    record = json.loads((run_dir / 'intent-record.json').read_text(encoding='utf-8'))
    raw = (run_dir / 'contract.yaml').read_bytes()
    digest = compiler.req.contract_digest(yaml.safe_load(raw), raw_yaml=raw)
    for obj in (status, record, terminal[0]['payload']):
        assert obj['planner_compatible'] is ok
        assert obj['planner_problems'] == problems and obj['grounding_problems'] == grounding
        assert obj['contract_sha256'] == digest['raw_sha256']
        assert obj['canonical_contract_sha256'] == digest['canonical_sha256']
        assert bool(obj.get('error')) == (not ok)
        assert obj['outcome'] == ('accepted' if ok else 'failed')
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=tmp_path))
    with TestClient(app) as client:
        prefix = '/api/factory/intent/runs/' + run_dir.name
        assert client.get(prefix + '/contract.yaml').status_code == (200 if ok else 404)
        detail = client.get(prefix).json()
        assert detail['grounding_problems'] == grounding
        assert detail['planner_compatible'] is ok


# ---------------------------------------------------------------------------
# Targets: every target the Studio can send exists (a4e465, stringified preset target)
# ---------------------------------------------------------------------------

def _studio_targets() -> set[str]:
    page = FRONTEND_PAGE.read_text(encoding='utf-8')
    found = set(re.findall(r"target:\s*'([^']+)'", page))
    found |= set(re.findall(r"setRequestTarget\([^)]*\|\|\s*'([^']+)'\)", page))
    found.add(compiler.DEFAULT_TARGET)
    found |= {str(p['target']) for p in compiler.presets()}
    return found


def test_every_target_the_studio_can_send_is_a_known_target():
    known = {tid for tid, _ in discover_ontology_targets()}
    assert _studio_targets() <= known, sorted(_studio_targets() - known)


# ---------------------------------------------------------------------------
# Verbatim provenance: user words are kept and never trip the authored-field rules (52c8f4)
# ---------------------------------------------------------------------------

DIRTY_FRAGMENTS = [
    '-m /fixture.gguf -ngl 99 -c 128 -t 2', '--ctx-size 16384', 'stories260K.gguf', 'moe_cache.cpp',
    'https://example.org/spec', 'bench.py', 'wait_for_report false.', 'a: b, c: d', '模型 预载 专家',
]


@pytest.mark.parametrize('seed', range(5))
def test_request_words_survive_verbatim_and_verify(tmp_path, seed):
    rng = random.Random(seed)
    base = _preload_request()
    extras = rng.sample(DIRTY_FRAGMENTS, rng.randint(1, 4))
    text = base + ' Use ' + ' and '.join(extras) + '.'
    work = tmp_path / 'w'
    g = run_cli('ground', '--text', text, '--id', 'muse-nvfp4-preload', '--out-dir', str(work))
    assert g.returncode == 0, g.stderr
    (work / 'decision.yaml').write_text(
        yaml.safe_dump(base_preload_decision('muse-nvfp4-preload'), sort_keys=False, allow_unicode=True), encoding='utf-8')
    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, v.stdout + v.stderr
    contract = load_yaml(work / 'contract.yaml')
    assert contract['objective']['request'] == text


# ---------------------------------------------------------------------------
# IDs: a reference the current target does not define is rejected loudly (N-inst-c-peak)
# ---------------------------------------------------------------------------

def _skill_ids() -> set[str]:
    return set(ID_PATTERN.findall((ONTO_DIR / 'compiler' / 'SKILL.md').read_text(encoding='utf-8')))


@pytest.fixture(scope='module')
def preload_defined_ids(tmp_path_factory) -> set[str]:
    work = tmp_path_factory.mktemp('ids')
    g = run_cli('ground', '--text', _preload_request(), '--id', 'muse-nvfp4-preload', '--out-dir', str(work))
    assert g.returncode == 0, g.stderr
    (work / 'decision.yaml').write_text(
        yaml.safe_dump(base_preload_decision(), sort_keys=False, allow_unicode=True), encoding='utf-8')
    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, v.stdout
    text = (work / 'ground.yaml').read_text(encoding='utf-8') + (work / 'contract.yaml').read_text(encoding='utf-8')
    return set(ID_PATTERN.findall(text))


def test_undefined_ids_named_in_guidance_are_rejected_with_canonical_hint(tmp_path, preload_defined_ids):
    undefined = sorted(i for i in _skill_ids() | {'N-inst-c-nonexistent', 'U-c-nonexistent'}
                       if i not in preload_defined_ids and not i.endswith(('-mech', '-inst')))
    assert undefined
    for ident in undefined:
        work = tmp_path / ident
        g = run_cli('ground', '--text', _preload_request(), '--id', 'muse-nvfp4-preload', '--out-dir', str(work))
        assert g.returncode == 0, g.stderr
        dec = base_preload_decision()
        if ident.startswith('U-'):
            held = next(o for o in dec['obligations'] if 'withheld' in (o.get('verdict') or {}))
            held['verdict']['withheld'] = ident
        else:
            dec['obligations'][0].setdefault('depends_on', []).append(ident)
        (work / 'decision.yaml').write_text(yaml.safe_dump(dec, sort_keys=False, allow_unicode=True), encoding='utf-8')
        v = run_cli('verify', '--work-dir', str(work))
        out = v.stdout + v.stderr
        assert v.returncode != 0, ident
        assert ident in out and 'Canonical IDs for this target:' in out, (ident, out[-800:])


# ---------------------------------------------------------------------------
# Undecided target requirements never carry an absolute rule (cc9e4b)
# ---------------------------------------------------------------------------

def test_absolute_rule_on_any_undecided_requirement_is_rejected(tmp_path, preload_defined_ids):
    undecided = sorted(i[2:] for i in preload_defined_ids if re.fullmatch(r'U-c-[a-z0-9-]+', i))
    assert undecided
    template = next(o for o in base_preload_decision()['obligations']
                    if (o.get('from') or {}).get('origin') == 'target_requirement' and o.get('form') == 'bound'
                    and 'rule' in (o.get('verdict') or {}))
    for rid in undecided:
        work = tmp_path / rid
        g = run_cli('ground', '--text', _preload_request(), '--id', 'muse-nvfp4-preload', '--out-dir', str(work))
        assert g.returncode == 0, g.stderr
        dec = base_preload_decision()
        ob = copy.deepcopy(template)
        ob['id'] = 'O99'
        ob['from'] = dict(ob['from'], requirement=rid)
        ob['bound'] = dict(ob['bound'], basis='absolute', relation='at_most', against='1 GiB')
        dec['obligations'].append(ob)
        (work / 'decision.yaml').write_text(yaml.safe_dump(dec, sort_keys=False, allow_unicode=True), encoding='utf-8')
        v = run_cli('verify', '--work-dir', str(work))
        assert v.returncode != 0, rid
        assert f'absolute rule given on undecided target requirement {rid}' in v.stdout + v.stderr, rid


# ---------------------------------------------------------------------------
# A mis-split YAML flow string can never pass the decision shape (52c8f4 round 1)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('seed', range(10))
def test_unquoted_comma_in_a_flow_string_is_rejected_or_kept_whole(seed):
    rng = random.Random(seed)
    words = ['Stop at Factory publication', 'wait_for_report false.', 'seed 42', 'temperature 0', 'cap: 1 GiB']
    quote = ', '.join(rng.sample(words, rng.randint(2, 4)))
    snippet = f'from: {{origin: request, quote: {quote}}}'
    try:
        parsed = yaml.safe_load(snippet)['from']
    except yaml.YAMLError:
        return
    schema = json.loads(DECISION_SCHEMA.read_text(encoding='utf-8'))
    dec = base_preload_decision()
    dec['obligations'][0]['from'] = parsed
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(dec))
    if parsed.get('quote') != quote:
        assert errors, parsed


# ---------------------------------------------------------------------------
# Presets: Stage 1 reports what the compiler actually checked (shipped presets shown as verified)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('preset_id', compiler.OFFICIAL_TASK_ORDER)
def test_preset_outcome_matches_the_compiler_schema_and_claims_only_what_ran(tmp_path, preset_id):
    run_dir = tmp_path / preset_id
    compiler.IntentRun(run_dir).update(state='pending', created=time.time())
    status = compiler.materialize_preset(preset_id, run_dir)
    contract = load_yaml(run_dir / 'contract.yaml')
    findings = compiler.contract_schema_findings(contract, ONTO_DIR)
    assert (status['state'] == 'succeeded') == (not findings), (status, findings[:3])
    assert status['findings'] == len(findings) or status.get('verification') != 'schema_only'
    check = (run_dir / 'check.txt').read_text(encoding='utf-8')
    if status.get('verification') == 'schema_only':
        assert 'Verified' not in check and 'not re-run' in check or findings
    if status['planner_compatible']:
        assert status['state'] == 'succeeded'



# ---------------------------------------------------------------------------
# improve: "this requirement is the aim" has one spelling, `as: aim` (MiMo improve compile, Dec 3)
# ---------------------------------------------------------------------------

IMPROVE = Path(__file__).resolve().parent / 'fixtures' / 'improve-peak-within-budget'


@pytest.fixture(scope='module')
def improve_ground(tmp_path_factory) -> Path:
    work = tmp_path_factory.mktemp('improve-ground')
    g = run_cli('ground', '--input', str(IMPROVE / 'request.json'), '--out-dir', str(work))
    assert g.returncode == 0, g.stderr
    return work


def _verify_improve(tmp_path: Path, ground: Path, decision: dict) -> subprocess.CompletedProcess[str]:
    import shutil
    work = tmp_path / f'w{len(list(tmp_path.iterdir()))}'
    shutil.copytree(ground, work)
    (work / 'decision.yaml').write_text(yaml.safe_dump(decision, sort_keys=False, allow_unicode=True), encoding='utf-8')
    return run_cli('verify', '--work-dir', str(work))


def test_as_aim_alone_satisfies_the_aim_an_improve_contract_owes(tmp_path, improve_ground):
    dec = load_yaml(IMPROVE / 'decision.yaml')
    for o in dec['obligations']:
        if o['from'].get('item') == 'AIM':
            del o['from']['item']
    v = _verify_improve(tmp_path, improve_ground, dec)
    assert v.returncode == 0, v.stdout + v.stderr


def test_every_aimed_requirement_without_an_aim_bound_fails_with_both_remedies(tmp_path, improve_ground):
    base = load_yaml(IMPROVE / 'decision.yaml')
    terms = base['objective']['in_target_terms']
    aimed = set(terms.get('requirements') or ([terms['aims_at']] if terms.get('aims_at') else []))
    others = sorted({o['from']['requirement'] for o in base['obligations']
                     if o['from'].get('origin') == 'target_requirement'} - aimed)
    assert others
    for rid in others:
        dec = copy.deepcopy(base)
        dec['objective']['in_target_terms'].pop('aims_at', None)
        dec['objective']['in_target_terms']['requirements'] = sorted(aimed | {rid})
        v = _verify_improve(tmp_path, improve_ground, dec)
        out = v.stdout + v.stderr
        assert v.returncode != 0, rid
        assert f'owes AIM for {rid}' in out and 'as: aim' in out and 'as: guard' in out, (rid, out[-600:])


# ---------------------------------------------------------------------------
# Ontology input: a target that breaks the ontology schema is rejected, never absorbed (MiMo target, Dec 3)
# ---------------------------------------------------------------------------

def _invalid_status_copy(tmp_path: Path, target_path: Path, bad: str) -> tuple[Path, int]:
    import shutil
    onto = tmp_path / 'system-ontology'
    shutil.copytree(ONTO_DIR, onto, ignore=shutil.ignore_patterns('runs', '__pycache__'))
    rel = target_path.resolve().relative_to(ONTO_DIR.resolve())
    text = (onto / rel).read_text(encoding='utf-8')
    new, n = re.subn(r'(\bstatus:\s*)(assumed|simulated|derived|proposed|reported|vendor_stated|measured)\b',
                     lambda m: m.group(1) + bad, text, count=2)
    (onto / rel).write_text(new, encoding='utf-8')
    return onto, n


@pytest.mark.parametrize('bad', ['required', 'decided', 'confirmed'])
@pytest.mark.parametrize('target_id,target_path', discover_ontology_targets(), ids=lambda v: str(v).split('/')[-2] if '/' in str(v) else str(v))
def test_target_breaking_the_ontology_schema_is_rejected_not_absorbed(tmp_path, target_id, target_path, bad):
    onto, changed = _invalid_status_copy(tmp_path, target_path, bad)
    if not changed:
        pytest.skip(f'{target_id} has no status field to corrupt')
    doc = run_cli('doctor', '--ontology', str(onto), '--target', target_id)
    assert 'INVALID' in doc.stdout and 'NOT READY' in doc.stdout, doc.stdout[-600:]
    g = run_cli('ground', '--ontology', str(onto), '--target', target_id,
                '--text', 'Improve inference on the target machine.', '--out-dir', str(tmp_path / 'work'))
    assert g.returncode != 0
    assert 'does not pass the ontology schema' in g.stderr and f"'{bad}' is not one of" in g.stderr, g.stderr[-600:]
    assert not (tmp_path / 'work' / 'ground.yaml').exists()


@pytest.mark.parametrize('target_id,target_path', discover_ontology_targets(), ids=lambda v: str(v).split('/')[-2] if '/' in str(v) else str(v))
def test_every_shipped_target_passes_the_ontology_schema(target_id, target_path):
    doc = run_cli('doctor', '--target', target_id)
    assert 'INVALID' not in doc.stdout, doc.stdout[-600:]
