"""Official TaskInput loader and canonical extractor (``schema: intent.contract/2`` YAML).

``intent.contract/2`` YAML is the sole accepted TaskInput format for the TaskGraph Planner.
Legacy custom formats (``factory.task-input/1`` / ``factory.requirements/1`` JSON) are
explicitly rejected. All field normalization and ``factory.contract/2`` projection live here
so planner modules share a single source of truth.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

import yaml

from . import contract_v2

FORMAT = 'intent.contract/2'
FORMATS = frozenset({FORMAT})
LEGACY_FORMATS = frozenset({'factory.task-input/1', 'factory.requirements/1'})
SCHEMA = Path(__file__).with_name('schemas') / 'intent-contract-2.schema.json'
SHIPPED = Path(__file__).with_name('requirements')

_BETTER_MAP = {
    'lower_is_better': 'lower',
    'higher_is_better': 'higher',
    'none': 'none',
    'lower': 'lower',
    'higher': 'higher',
}


def input_id(document):
    """Canonical TaskInput identifier from ``contract.id``."""
    if not isinstance(document, dict):
        return None
    contract = document.get('contract')
    if isinstance(contract, dict) and contract.get('id'):
        return str(contract['id'])
    return None


def objective_info(document):
    """Structured ``objective`` block from an ``intent.contract/2`` document."""
    obj = document.get('objective') if isinstance(document, dict) else None
    return dict(obj) if isinstance(obj, dict) else {}


def objective_text(document):
    """Natural-language main objective request string."""
    return str(objective_info(document).get('request') or '').strip()


def objective_terms(document):
    """Target sub-module change declarations from ``objective.in_target_terms.changes``."""
    terms = objective_info(document).get('in_target_terms')
    if not isinstance(terms, dict):
        return []
    return [dict(c) for c in (terms.get('changes') or []) if isinstance(c, dict)]


def engine_info(document):
    """Normalized engine metadata ``{name, repository, source, revision, description_status}``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    engine = subject.get('engine') if isinstance(subject.get('engine'), dict) else {}
    repo = str(engine.get('repository') or engine.get('source') or '')
    return {
        'name': str(engine.get('name') or 'llama.cpp'),
        'repository': repo,
        'source': repo,
        'revision': str(engine.get('revision') or ''),
        'description_status': str(engine.get('description_status') or ''),
    }


def model_info(document):
    """Normalized model metadata ``{name, checkpoint, manifest, format, profile}``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    model = subject.get('model') if isinstance(subject.get('model'), dict) else {}
    checkpoint_raw = model.get('checkpoint')
    if isinstance(checkpoint_raw, dict):
        checkpoint = str(checkpoint_raw.get('value') or '')
        manifest = str(checkpoint_raw.get('manifest') or '')
    else:
        checkpoint = str(checkpoint_raw or '')
        manifest = str(model.get('manifest') or '')
    profile = model.get('profile') if isinstance(model.get('profile'), dict) else {}
    fmt = str(profile.get('checkpoint_format') or model.get('format') or '')
    return {
        'name': str(model.get('name') or 'target model'),
        'description': str(model.get('description') or ''),
        'checkpoint': checkpoint,
        'manifest': manifest,
        'format': fmt,
        'profile': dict(profile),
    }


def _slug_profile(raw: str) -> str:
    cleaned = re.sub(r'[^a-z0-9._-]+', '-', (raw or '').strip().lower()).strip('-')
    return cleaned or 'target'


def target_info(document):
    """Normalized machine/target descriptor derived from ``subject.machine``."""
    subject = (document.get('subject') or {}) if isinstance(document, dict) else {}
    machine = subject.get('machine') if isinstance(subject.get('machine'), dict) else {}
    platform = machine.get('platform') if isinstance(machine.get('platform'), dict) else {}

    name = str(machine.get('name') or 'target')
    hardware = str(machine.get('hardware') or '')
    gpu = str(platform.get('gpu') or '')
    arch = str(platform.get('arch') or '')
    cuda = str(platform.get('cuda') or '')
    hw_hint = f'{name} {hardware} {gpu}'.lower()

    if 'dgx-spark' in hw_hint or 'dgx spark' in hw_hint or 'gb10' in hw_hint:
        profile = 'spark-gb10'
    elif 'jetson' in hw_hint or 'orin' in hw_hint:
        profile = 'jetson-orin'
    elif hardware:
        profile = _slug_profile(hardware.rsplit('/', 1)[-1])
    else:
        profile = _slug_profile(name)

    sm_raw = platform.get('sm')
    if sm_raw is not None and str(sm_raw).strip():
        sm = str(sm_raw).strip().removeprefix('sm_')
    elif 'gb10' in hw_hint or 'blackwell' in hw_hint or 'dgx-spark' in hw_hint:
        sm = '121'
    else:
        sm = ''

    memory_gb = machine.get('memory_gb')
    pools = platform.get('allocatable_pools') if isinstance(platform.get('allocatable_pools'), list) else []
    if memory_gb is None and pools:
        first_pool = pools[0] if isinstance(pools[0], dict) else {}
        val = first_pool.get('value')
        if isinstance(val, (int, float)):
            memory_gb = float(val)

    return {
        'profile': profile,
        'name': name,
        'machine': f'{name} GB10' if ('gb10' in gpu.lower() and 'gb10' not in name.lower()) else name,
        'hardware': hardware,
        'environment': str(machine.get('environment') or ''),
        'arch': arch,
        'gpu': gpu,
        'cuda': cuda,
        'sm': sm,
        'memory_gb': memory_gb,
        'unified_memory': bool(platform.get('unified_memory', False)),
        'node_count': int(machine.get('node_count') or 1),
    }


DEFAULT_ALLOWED_EFFECTS = ('workspace.read', 'workspace.write', 'process.exec')
DEFAULT_BUDGET = {'max_turns': 300, 'wall_clock_s': 21600}


def constraints_info(document):
    """Normalized execution constraints ``{allowed_effects, budget, operational_notes}``.

    ``execution_constraints`` is optional in ``intent.contract/2``; when omitted by the
    Intent Compiler, safe factory defaults are supplied automatically.
    """
    has_ec = isinstance(document, dict) and isinstance(document.get('execution_constraints'), dict)
    ec = document['execution_constraints'] if has_ec else {}
    if has_ec and 'allowed_effects' in ec and ec['allowed_effects'] is not None:
        allowed_effects = [str(e) for e in ec['allowed_effects']]
    else:
        allowed_effects = list(DEFAULT_ALLOWED_EFFECTS)
    budget = ec.get('budget') if isinstance(ec.get('budget'), dict) else {}
    max_turns = budget.get('max_turns')
    wall_clock_s = budget.get('wall_clock_s')
    return {
        'allowed_effects': allowed_effects,
        'budget': {
            'max_turns': int(max_turns) if isinstance(max_turns, (int, float)) and max_turns > 0 else DEFAULT_BUDGET['max_turns'],
            'wall_clock_s': int(wall_clock_s) if isinstance(wall_clock_s, (int, float)) and wall_clock_s > 0 else DEFAULT_BUDGET['wall_clock_s'],
        },
        'operational_notes': [str(n) for n in (ec.get('operational_notes') or [])],
    }


def scope_parts(document):
    """Return ``(changed_parts, relied_on_parts, all_parts)`` from ``scope.parts``."""
    scope = (document.get('scope') or {}) if isinstance(document, dict) else {}
    parts = [dict(p) for p in (scope.get('parts') or []) if isinstance(p, dict)]
    changed = [p for p in parts if p.get('role') == 'changed']
    relied_on = [p for p in parts if p.get('role') != 'changed']
    return changed, relied_on, parts


def obligations_list(document):
    """Return the list of obligation mappings from ``obligations``."""
    raw = (document.get('obligations') or []) if isinstance(document, dict) else []
    return [dict(o) for o in raw if isinstance(o, dict)]


def measurement_info(document):
    """Return the normalized ``measurement`` block."""
    meas = (document.get('measurement') or {}) if isinstance(document, dict) else {}
    return {
        'workload': meas.get('workload') if isinstance(meas.get('workload'), dict) else {},
        'arms': [dict(a) for a in (meas.get('arms') or []) if isinstance(a, dict)],
        'held_equal': list(meas.get('held_equal') or []),
        'observed': dict(meas.get('observed') or {}) if isinstance(meas.get('observed'), dict) else {},
        'reference_evidence': meas.get('reference_evidence'),
    }


def open_info(document):
    """Return open questions, unmet needs, and target defects."""
    op = (document.get('open') or {}) if isinstance(document, dict) else {}
    return {
        'undecided': [dict(u) for u in (op.get('undecided') or []) if isinstance(u, dict)],
        'needs': [dict(n) for n in (op.get('needs') or []) if isinstance(n, dict)],
        'target_defects': [dict(d) for d in (op.get('target_defects') or []) if isinstance(d, dict)],
    }


def summary_metadata(document):
    """Compact JSON-ready summary used by HTTP API and UI views."""
    engine = engine_info(document)
    model = model_info(document)
    target = target_info(document)
    ec = constraints_info(document)
    changed, relied_on, _ = scope_parts(document)
    obs = obligations_list(document)
    meas = measurement_info(document)
    op = open_info(document)
    return {
        'id': input_id(document) or '',
        'schema': str(document.get('schema') or FORMAT),
        'objective': objective_text(document),
        'engine': engine,
        'model': model,
        'target': target,
        'constraints': {
            'allowed_effects': ec['allowed_effects'],
            'budget': ec['budget'],
        },
        'notes': ec['operational_notes'],
        'changed_parts': [p.get('node_type') for p in changed if p.get('node_type')],
        'relied_on_parts': [p.get('node_type') for p in relied_on if p.get('node_type')],
        'obligations_count': len(obs),
        'obligations': [
            {
                'id': o.get('id'),
                'form': o.get('form'),
                'statement': o.get('statement'),
                'judged_by': o.get('judged_by'),
                'deliverable_kind': (o.get('deliverable') or {}).get('kind')
                if isinstance(o.get('deliverable'), dict) else None,
            }
            for o in obs
        ],
        'arms': [a.get('id') for a in meas['arms'] if a.get('id')],
        'observed': list(meas['observed'].keys()),
        'open_counts': {
            'undecided': len(op['undecided']),
            'needs': len(op['needs']),
            'target_defects': len(op['target_defects']),
        },
        'open': op,
        'proposals': [dict(p) for p in (document.get('proposals') or []) if isinstance(p, dict)],
    }


def _arm_role(arm: dict, index: int, total: int) -> str:
    explicit = str(arm.get('role') or '').strip()
    if explicit in {'baseline', 'reference', 'yardstick', 'candidate', 'combined'}:
        return explicit
    aid = str(arm.get('id') or '').lower()
    if aid in {'reference', 'ref'}:
        return 'reference'
    if aid in {'baseline', 'stock'}:
        return 'baseline'
    if aid in {'on', 'combined'} or ('combined' in str(arm.get('is') or '').lower() and total > 2):
        return 'combined'
    if index == 0 and total > 1:
        return 'reference'
    return 'candidate'


def to_contract(document):
    """Build a valid ``factory.contract/2`` document from ``intent.contract/2``."""
    cid = input_id(document) or 'task'
    obj = objective_text(document) or 'Satisfy the official intent.contract/2 specification.'
    engine = engine_info(document)
    model = model_info(document)
    target = target_info(document)
    ec = constraints_info(document)
    changed, relied_on, _ = scope_parts(document)
    obs = obligations_list(document)
    meas = measurement_info(document)

    target_requires = {
        k: v for k, v in (
            ('machine', target['machine']),
            ('hardware', target['hardware']),
            ('arch', target['arch']),
            ('gpu', target['gpu']),
            ('cuda', target['cuda']),
            ('sm', f"sm_{target['sm']}" if target['sm'] else ''),
            ('nodes', target['node_count']),
        )
        if v not in ('', None)
    }

    arms_in = meas['arms']
    arms_out = []
    ref_arm_id = None
    for idx, arm in enumerate(arms_in):
        aid = str(arm['id'])
        role = _arm_role(arm, idx, len(arms_in))
        if role in {'reference', 'baseline'} and ref_arm_id is None:
            ref_arm_id = aid
        entry = {
            'id': aid,
            'role': role,
            'summary': str(arm.get('is') or arm.get('settings') or aid)[:500] or aid,
        }
        if role in {'candidate', 'combined'} and ref_arm_id and ref_arm_id != aid:
            entry['from'] = ref_arm_id
        arms_out.append(entry)

    non_ref_arms = [a['id'] for a in arms_out if a['role'] not in {'reference', 'baseline', 'yardstick'}]
    default_applies = non_ref_arms[:1] or ([arms_out[0]['id']] if arms_out else [])

    metrics_out = {}
    for mid, spec in meas['observed'].items():
        defn = spec.get('definition') if isinstance(spec.get('definition'), dict) else {}
        unit = str(spec.get('unit') or defn.get('unit') or defn.get('reported_unit') or 'value').strip() or 'value'
        better = _BETTER_MAP.get(str(spec.get('polarity') or 'none'), 'none')
        how = str(spec.get('quantity') or mid)
        if defn.get('timing_start') or defn.get('timing_end'):
            how = f"{how}: {defn.get('timing_start', '')} -> {defn.get('timing_end', '')}".strip(' :->')
        elif defn.get('pool'):
            how = f"{how} on {defn['pool']}"
        metrics_out[mid] = {'unit': unit, 'better': better, 'how': how or mid}

    if not metrics_out:
        metrics_out['primary_metric'] = {'unit': 'value', 'better': 'none', 'how': 'Measured task outcome'}

    primary = (
        'c-ttft' if 'c-ttft' in metrics_out else
        next((k for k, v in metrics_out.items() if v['better'] != 'none'), next(iter(metrics_out)))
    )

    checks_out = []
    valid_arm_set = {a['id'] for a in arms_out}
    for ob in obs:
        raw_arms = [str(a) for a in (ob.get('arms') or []) if str(a) in valid_arm_set]
        applies_to = raw_arms or default_applies or ['candidate']
        checks_out.append({
            'id': str(ob['id']),
            'does': str(ob['statement']).strip() or str(ob['id']),
            'applies_to': applies_to,
        })

    covers = [f"{p.get('node_type')} ({p.get('role')})" for p in (changed + relied_on) if p.get('node_type')]
    if not covers:
        covers = [obj[:300]]

    raw_ckpt = model['checkpoint'] or model['manifest'] or model['name']
    safe_file = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_ckpt.rsplit('/', 1)[-1]).strip('_') or 'model.safetensors'

    workload_def = meas['workload'].get('definition') or 'Run contract measurement workload.'
    contract = {
        'schema': contract_v2.SCHEMA_ID,
        'contract_id': cid,
        'version': int(document.get('contract', {}).get('version') or 1),
        'title': obj[:200],
        'purpose': obj,
        'scope': {
            'covers': covers,
            'excludes': ec['operational_notes'][:1] or ['Only the scoped engine components and contract checks.'],
        },
        'target': {
            'profile': target['profile'],
            'requires': target_requires,
        },
        'subject': {
            'engine': {k: v for k, v in (('name', engine['name']), ('source', engine['source']), ('revision', engine['revision'])) if v},
            'model': {
                'name': model['name'],
                'files': [{'name': safe_file, 'size': 0, 'sha256': None}],
            },
        },
        'workload': {
            'tool': 'bench',
            'argv': [],
            'requests': [{'id': 'workload_main', 'params': {'definition': str(workload_def)[:400]}}],
        },
        'arms': arms_out,
        'measurement': {
            'primary': primary,
            'metrics': metrics_out,
            'protocol': {
                'repeats': 1,
                'order': 'ABBA' if len(arms_out) >= 2 else 'sequential',
                'notes': '; '.join(str(x) for x in meas['held_equal'][:3]) or 'Projected from intent.contract/2 measurement.',
            },
        },
        'correctness': {
            'equivalence': 'approximate',
            'checks': checks_out,
        },
        'acceptance': {'rules': [obj]},
        'execution': {
            'by': 'lab_agent',
            'notes': 'Planned from intent.contract/2 YAML; executable downstream contract envelope.',
        },
        'provenance': {
            'notes': [f'Derived from {FORMAT} ({cid}).'],
        },
    }
    if ref_arm_id:
        contract['correctness']['reference'] = {'arm': ref_arm_id}
    if target.get('memory_gb'):
        contract['limits'] = {
            'memory_bytes': max(1, int(float(target['memory_gb']) * 1_000_000_000)),
            'wall_clock_s': max(1, int(ec['budget']['wall_clock_s'])),
        }
    return contract


def contract_of(document):
    """The validated ``factory.contract/2`` document implied by ``intent.contract/2``."""
    return contract_v2.validate(to_contract(document))


def contract_ids(contract):
    """``{arms, built_arms, checks, metrics}`` for an explicit ``factory.contract/2`` document."""
    arms = {arm['id']: arm['role'] for arm in contract['arms']}
    checks = {check['id']: check['does'] for check in contract['correctness']['checks']}
    metrics = list(contract['measurement']['metrics'])
    return {
        'arms': arms,
        'built_arms': [aid for aid, role in arms.items() if role != 'baseline' and role != 'reference'],
        'checks': checks,
        'metrics': metrics,
    }


def ids(document):
    """Canonical requirement identifiers extracted from ``intent.contract/2``."""
    obs = obligations_list(document)
    meas = measurement_info(document)
    arms_out = {}
    built_arms = []
    for idx, arm in enumerate(meas['arms']):
        aid = str(arm['id'])
        role = _arm_role(arm, idx, len(meas['arms']))
        arms_out[aid] = role
        if role not in {'reference', 'baseline'}:
            built_arms.append(aid)

    checks = {str(o['id']): str(o['statement']) for o in obs}
    metrics = list(meas['observed'].keys())
    all_criteria = list(dict.fromkeys([*checks.keys(), *metrics]))
    return {
        'arms': arms_out,
        'built_arms': built_arms,
        'checks': checks,
        'metrics': metrics,
        'all_criteria': all_criteria,
        'provide_ids': [str(o['id']) for o in obs if o.get('form') == 'provide'],
        'invariant_ids': [str(o['id']) for o in obs if o.get('form') == 'invariant'],
        'bound_ids': [str(o['id']) for o in obs if o.get('form') == 'bound'],
        'report_ids': [str(o['id']) for o in obs if o.get('form') == 'report'],
        'review_ids': [str(o['id']) for o in obs if o.get('judged_by') == 'review'],
    }


def problems(document):
    """Return every reason ``document`` is not a valid ``intent.contract/2`` TaskInput."""
    if not isinstance(document, dict):
        return ['TaskInput must be a YAML mapping (object), not ' + type(document).__name__]
    raw_legacy = document.get('format')
    if raw_legacy in LEGACY_FORMATS or (raw_legacy and document.get('schema') != FORMAT):
        return [
            f'Unsupported legacy format {raw_legacy!r}; only official schema {FORMAT!r} YAML is accepted'
        ]
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding='utf-8')))
    errors = sorted(validator.iter_errors(document), key=lambda e: [str(p) for p in e.absolute_path])
    found = [('/'.join(str(p) for p in e.absolute_path) or '(top)') + ': ' + e.message for e in errors]
    if found:
        return found

    seen_obs: set[str] = set()
    for ob in obligations_list(document):
        oid = str(ob['id'])
        if oid in seen_obs:
            found.append(f'obligations/{oid}: duplicate obligation id')
        seen_obs.add(oid)

    meas = measurement_info(document)
    seen_arms: set[str] = set()
    for arm in meas['arms']:
        aid = str(arm['id'])
        if aid in seen_arms:
            found.append(f'measurement/arms/{aid}: duplicate arm id')
        seen_arms.add(aid)

    return found


def parse_text(text: str) -> dict:
    """Parse YAML text as an ``intent.contract/2`` document and validate it strictly."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Empty TaskInput YAML')
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f'Invalid YAML syntax: {exc}') from None
    found = problems(document)
    if found:
        raise ValueError('Invalid intent.contract/2 TaskInput: ' + '; '.join(found[:20]))
    return document


def dump_yaml(document: dict) -> str:
    """Serialize an ``intent.contract/2`` dict cleanly to YAML."""
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)


def load(path):
    """Load and validate an ``intent.contract/2`` YAML file from ``path``."""
    p = Path(path)
    if p.suffix.lower() == '.json':
        raise ValueError(
            f'Unsupported legacy JSON TaskInput {p.name}; only official {FORMAT} YAML (.yaml/.yml) is accepted'
        )
    text = p.read_text(encoding='utf-8')
    return parse_text(text)


def shipped():
    """All valid ``intent.contract/2`` YAML files under ``factory/requirements/``, keyed by ``contract.id``."""
    found = {}
    if SHIPPED.is_dir():
        paths = sorted([*SHIPPED.glob('*.yaml'), *SHIPPED.glob('*.yml')])
        for path in paths:
            doc = yaml.safe_load(path.read_text(encoding='utf-8'))
            if isinstance(doc, dict) and input_id(doc):
                doc_with_raw = dict(doc)
                found[input_id(doc_with_raw)] = doc_with_raw
    return found


def shipped_with_raw():
    """Return ``{id: (document, raw_yaml_text, filename)}`` for UI and API inspection."""
    found = {}
    if SHIPPED.is_dir():
        paths = sorted([*SHIPPED.glob('*.yaml'), *SHIPPED.glob('*.yml')])
        for path in paths:
            raw = path.read_text(encoding='utf-8')
            doc = yaml.safe_load(raw)
            cid = input_id(doc)
            if isinstance(doc, dict) and cid:
                found[cid] = (doc, raw, path.name)
    return found
