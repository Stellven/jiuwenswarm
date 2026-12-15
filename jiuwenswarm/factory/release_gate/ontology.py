"""Stage the release pack and target in the managed wave's private ontology."""
from __future__ import annotations

import hashlib
import json
import shutil

import yaml

from .. import requirements
from .contract import MODEL, TARGET, GateError

PACK = 'granite-4.0-h-tiny-q4-k-m'
CHECKPOINT = f'model/{PACK}'
FILES = [{'name': MODEL['filename'], 'size': MODEL['size'], 'sha256': MODEL['sha256']}]


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


MANIFEST = {'format': 'factory.pack-manifest/1', 'files': FILES}


def prepare_ontology(source, destination, *, provenance='M2 Bluezone release gate #299'):
    # The portable hardware ID and shared target contracts stay canonical. The
    # wave's private compiler catalog binds only its release weight stratum.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
    models = destination / 'examples/given/bluezone-sm89.yaml'
    objects = list(yaml.safe_load_all(models.read_text(encoding='utf-8')))
    old, = [obj for obj in objects if obj['kind'] == 'model']
    model = dict(old, id=CHECKPOINT, title='IBM Granite 4.0 H Tiny Q4_K_M')
    (models.parent / f'{PACK}.yaml').write_text(yaml.safe_dump(model, sort_keys=False), encoding='utf-8')

    spec = destination / 'examples/specs/bluezone-sm89.target.yaml'
    target = yaml.safe_load(spec.read_text(encoding='utf-8'))
    target['title'] = 'Granite-4.0-H-Tiny Q4_K_M on Bluezone with F16 KV'
    target['given']['model'] = CHECKPOINT
    target['delivery']['model_checkpoint'] = {
        'value': CHECKPOINT, 'resolution': 'required', 'source': provenance,
    }
    clauses = {row['id']: row for row in target['contract']['requirements']}
    clauses['c-quant-lock'].update(status='proposed', source=provenance,
                                   text='Keep Q4_K_M weights and F16 K/V in every measured arm.')
    clauses['c-quality']['baseline'] = f'stock llama-server on {CHECKPOINT}, temperature 0 (greedy), seed 42.'
    spec.write_text(yaml.safe_dump(target, sort_keys=False), encoding='utf-8')

    catalog = destination / 'compiler/references/spark-pack-catalog.json'
    data = json.loads(catalog.read_text(encoding='utf-8'))
    data['packs'][PACK] = {
        'label': 'Granite-4.0-H-Tiny Q4_K_M', 'quant': MODEL['quant'], 'recipe': 'q4-k-m',
        'model_id': CHECKPOINT, 'target_id': TARGET, 'physical_target': TARGET,
        'manifest': MANIFEST, 'manifest_sha256': _digest(MANIFEST),
        'verified_pack_identity': _digest([dict(file, role='shard') for file in FILES]),
        'total_bytes': MODEL['size'],
    }
    catalog.write_text(json.dumps(data, indent=2), encoding='utf-8')
    return spec


def verify_contract(document, count):
    model = requirements.model_info(document)
    if (model['checkpoint'] != CHECKPOINT or model['pack_id'] != PACK or model['quant'] != MODEL['quant']
            or model['manifest_sha256'] != _digest(MANIFEST) or model['files'] != FILES):
        raise GateError('failed', 'compiled_model_pin_mismatch')
    delivery = requirements.delivery_info(document)
    if (not delivery['source_only'] or delivery['min_deliveries'] != count or delivery['max_deliveries'] != count
            or any(row.get('deliverable', {}).get('kind') == 'build' for row in document['obligations'])):
        raise GateError('failed', 'compiled_delivery_policy_mismatch')


def verify_plan(graph, count):
    deliver = [node['node_id'] for node in graph['nodes'] if node.get('kind') == 'deliver']
    leaves = set(deliver)
    routes = graph['delivery_routes']
    if (len(deliver) != count or len(leaves) != count or len(routes) != count
            or {route['deliver_node_id'] for route in routes} != leaves):
        raise GateError('failed', 'candidate_cap_invalid')
    if any(route.get('delivery_mode') != 'source_only' or route.get('pack_id') != PACK
           or route.get('pack_manifest_sha256') != _digest(MANIFEST) for route in routes):
        raise GateError('failed', 'planned_model_pin_mismatch')
    return leaves
