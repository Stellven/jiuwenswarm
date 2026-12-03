"""Planner intake & PR #31 contract alignment functional tests (Issue #40)."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from jiuwenswarm.factory import (
    ai_planner,
    contract_v2,
    node_contract,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    requirements as req,
)

REPO = Path(__file__).resolve().parents[3]
SHIPPED = REPO / 'jiuwenswarm' / 'factory' / 'requirements'
ONTOLOGY = REPO / 'system-ontology'


def test_intake_all_official_and_pr31_example_contracts_valid():
    """All shipped and upstream example intent.contract/2 YAML files pass intake, schema, and factory.contract/2 projection."""
    upstream_schema = json.loads((ONTOLOGY / 'compiler' / 'references' / 'contract.schema.json').read_text(encoding='utf-8'))
    upstream_validator = Draft202012Validator(upstream_schema)

    paths = [
        SHIPPED / '6-compose-ttft-features.contract.yaml',
        SHIPPED / 'muse-q2-ttft-v2.contract.yaml',
        SHIPPED / 'star-deepseek-v2.contract.yaml',
        ONTOLOGY / 'compiler' / 'examples' / 'muse-nvfp4-preload' / 'contract.yaml',
        ONTOLOGY / 'compiler' / 'examples' / 'muse-nvfp4-task-input-demo' / 'contract.yaml',
    ]
    for path in paths:
        doc = req.load(path)
        assert req.problems(doc) == [], f'{path.name} failed req.problems'
        projected = req.contract_of(doc)
        contract_v2.validate(projected)
        if path.name == '6-compose-ttft-features.contract.yaml' or 'system-ontology' in str(path):
            errs = [e.message for e in upstream_validator.iter_errors(doc)]
            assert errs == [], (path.name, errs)


def test_intake_empty_observed_pure_build_and_operational_notes_separation(tmp_path: Path):
    """Pure build smoke contract with measurement.observed={} and scope.parts=[] passes intake + TLC and keeps operational_notes out of scope.excludes."""
    doc = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'smoke-empty-observed', 'version': 1, 'state': 'accepted'},
        'objective': {
            'kind': 'deliver',
            'request': 'Build stock llama.cpp container image on DGX Spark for MiMo smoke readiness check.',
            'in_target_terms': {'items': ['container']},
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613',
            },
            'model': {'name': 'MiMo-7B'},
            'machine': {
                'name': 'DGX Spark',
                'hardware': 'hw/dgx-spark',
                'platform': {'arch': 'arm64', 'gpu': 'NVIDIA GB10 (Blackwell)', 'cuda': '13.0'},
            },
        },
        'scope': {'means': 'none', 'parts': []},
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Build stock llama.cpp image from pinned commit 9048bad8.',
                'deliverable': {'kind': 'build'},
            }
        ],
        'measurement': {
            'arms': [{'id': 'delivered', 'is': 'stock build image'}],
            'observed': {},
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'process.exec'],
            'budget': {'max_turns': 80, 'wall_clock_s': 3600},
            'operational_notes': ['Do not push to remotes.', 'Lab agent executes runtime probes.'],
        },
    }
    assert req.problems(doc) == []
    c_doc = req.contract_of(doc)
    assert all('remotes' not in x and 'Lab agent' not in x for x in c_doc['scope']['excludes'])
    assert any('Do not push to remotes.' in n for n in c_doc['provenance']['notes'])

    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)
    assert sel['no_code_change'] is True
    assert sel['candidates'] == []
    assert sel['missing_capabilities'] == []

    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build engine image.', 'depends_on': ['inspect_engine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver engine image.', 'depends_on': ['build_candidate']},
        ],
    }
    nc_doc, plan, _ = plan_compile.compile_plan(ir, sel, doc, catalog=cat)
    assert plan_checks.run(nc_doc, plan, doc, cat)[0] == []
    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    assert by_id['build_candidate']['outputs'][0]['kind'] == 'image'
    assert by_id['deliver']['inputs'][0] == {'name': 'image', 'from': 'build_candidate.image'}

    async def invoke_ir(_p: str, _s: str) -> dict:
        return {'text': json.dumps(ir), 'identity': 'functional-intake'}

    status = asyncio.run(ai_planner.synthesize(doc, tmp_path / 'plan-smoke', invoke=invoke_ir))
    assert status['state'] == 'succeeded', status
    nc_out = node_contract.from_contract(json.loads((tmp_path / 'plan-smoke' / 'contract.json').read_text(encoding='utf-8')))
    for n in nc_out['nodes']:
        assert set(n['work']['helpful_ccs']) <= plan_ir.PURE_BUILD_ALLOWED_CCS


def test_intake_pr31_dataset_gating_blocks_smoke_and_partial_from_production():
    """PR #31 datasets with smoke_only/partial status are unpacked with aligned fields and blocked from production nodes."""
    demo = copy.deepcopy(req.load(ONTOLOGY / 'compiler' / 'examples' / 'muse-nvfp4-task-input-demo' / 'contract.yaml'))
    ws = {r['id']: r for r in req.workspace_resources_info(demo)}
    assert ws['doc-preload-note']['kind'] == 'document'
    assert ws['doc-preload-note']['size_bytes'] == 2519
    assert ws['ds-ranking']['kind'] == 'dataset'
    assert ws['ds-ranking']['satisfies_need'] == 'N-ranking'
    assert ws['ds-ranking']['production_eligible'] is False
    assert ws['ds-ranking']['qualification_status'] == 'smoke_only'

    cat = plan_catalog.load()
    sel = plan_select.context(demo, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'needs': ['N-ranking'],
             'objective': 'Implement startup preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['integrate_residency']},
            {'id': 'measure_full', 'kind': 'measure', 'needs': ['N-ranking'],
             'objective': 'Measure TTFT and quality across reference, off, and on arms.', 'depends_on': ['build_candidate']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.', 'depends_on': ['build_candidate', 'measure_full']},
        ],
    }
    nc_doc, plan, _ = plan_compile.compile_plan(ir, sel, demo, catalog=cat)
    assert plan_checks.run(nc_doc, plan, demo, cat)[0] == []
    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    for nid in ('integrate_residency', 'build_candidate', 'measure_full', 'deliver'):
        in_refs = {i['from'] for i in by_id[nid].get('inputs', [])}
        assert 'contract:ds-ranking' not in in_refs
        assert 'contract:ds-speed-prompts' not in in_refs
        assert 'contract:ds-gsm8k-smoke' not in in_refs
