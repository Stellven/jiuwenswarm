"""Independent post-fix property-based invariant test suite for Stage-1 Intent Compiler.

Maps 1-to-1 to invariants P1-P7 (I1-I6) using deterministic parametric/combinatorial
generators driving the real ``intent_compile.py`` CLI, ``check_core.py``, Stage-1
orchestrator (``jiuwenswarm.factory.intent_compiler``), Stage-1 HTTP API
(``factory_intent_http``), and Stage-2 Planner intake (``requirements.problems``).
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.factory import footage, intent_compiler as compiler, requirements as req
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_DIR = compiler.ontology_root()
COMPILER_CLI = ONTO_DIR / 'compiler' / 'intent_compile.py'
SCRIPTS_DIR = ONTO_DIR / 'compiler' / 'scripts'
CHECK_CORE = SCRIPTS_DIR / 'check_core.py'
EXAMPLES = ONTO_DIR / 'compiler' / 'examples'
PRELOAD = EXAMPLES / 'muse-nvfp4-preload'
DEMO = EXAMPLES / 'muse-nvfp4-task-input-demo'
MUSE_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'
QWEN_TARGET = 'spec/qwen-flash-on-pc/target'
PINNED_REPO = 'https://github.com/ggml-org/llama.cpp'
PINNED_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'

RUNS = '/api/factory/intent/runs'
ORIGIN = {'Origin': 'http://testserver'}


# ---------------------------------------------------------------------------
# Helpers & deterministic parametric generators
# ---------------------------------------------------------------------------

def _cli_env() -> dict[str, str]:
    return {
        **os.environ,
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONIOENCODING': 'utf-8',
        'PYTHONUTF8': '1',
    }


def run_cli(*args: str, cwd: Path = REPO_ROOT, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-B', str(COMPILER_CLI), *args],
        cwd=str(cwd),
        env=_cli_env(),
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=timeout,
        check=False,
    )


def run_check_core(req_path: Path, contract_path: Path, out_check: Path, *, onto: Path = ONTO_DIR) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable, '-B', str(CHECK_CORE),
            '--request', str(req_path),
            '--contract', str(contract_path),
            '--ontology', str(onto),
            '--out-check', str(out_check),
        ],
        cwd=str(REPO_ROOT),
        env=_cli_env(),
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
        check=False,
    )


def load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def dump_yaml(path: Path, data: Any) -> None:
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding='utf-8',
        newline='\n',
    )


def client_for(root: Path, invoke=None) -> TestClient:
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root, ontology_dir=ONTO_DIR, invoke=invoke))
    return TestClient(app)


def poll_run(client: TestClient, run_id: str, timeout: float = 120.0) -> dict[str, Any]:
    url = f'{RUNS}/{run_id}'
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(url)
        assert resp.status_code == 200, resp.text
        detail = resp.json()
        if detail['status']['state'] not in {'pending', 'running'}:
            return detail
        time.sleep(0.15)
    raise AssertionError(f'Timed out waiting for intent run {run_id}; last state={detail.get("status")}')


def _extended_path(path: Path) -> Path:
    raw = str(path.resolve())
    if os.name != 'nt' or raw.startswith('\\\\?\\'):
        return path
    if raw.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + raw[2:])
    return Path('\\\\?\\' + raw)


def _extended_rmtree(path: Path) -> None:
    target = _extended_path(path)
    if not target.exists():
        return

    def _onerr(func, p, exc_info):
        if os.name == 'nt' and isinstance(exc_info[1], PermissionError):
            os.chmod(p, stat.S_IWRITE)
            func(p)
        else:
            raise exc_info[1]

    shutil.rmtree(target, onerror=_onerr)


def discover_ontology_targets(onto: Path = ONTO_DIR) -> list[tuple[str, Path]]:
    """Dynamically discover every target spec YAML under system-ontology/."""
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for p in sorted(onto.rglob('*target*.yaml')):
        try:
            doc = yaml.safe_load(p.read_text(encoding='utf-8'))
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict) and doc.get('kind') == 'engine_spec' and doc.get('spec_level') == 'target':
            tid = str(doc.get('id') or '').strip()
            if tid and tid not in seen:
                seen.add(tid)
                found.append((tid, p))
    return found


def base_preload_decision(req_id: str = 'muse-nvfp4-preload') -> dict[str, Any]:
    dec = copy.deepcopy(load_yaml(PRELOAD / 'decision.yaml'))
    dec['request_id'] = req_id
    return dec


def make_qwen_behavior_decision(
    req_id: str = 'qwen-behavior-check',
    *,
    equiv_relation: str = 'holds',
    equiv_basis: str = 'absolute',
    quote_opt_on: str = 'startup expert preloading into fast GPU cache',
) -> dict[str, Any]:
    """Construct a valid intent.decision/1 for spec/qwen-flash-on-pc/target (with c-equiv behavior req)."""
    return {
        'schema': 'intent.decision/1',
        'request_id': req_id,
        'written_by': {'agent': 'invariant-test-suite', 'instructions': 'SKILL.md'},
        'objective': {
            'kind': 'change',
            'in_target_terms': {
                'changes': [{'part': 'residency-policy', 'form_added': 'a preloaded list'}],
                'optional': False,
            },
        },
        'scope': {
            'parts': [
                {
                    'node_type': 'residency-policy',
                    'role': 'changed',
                    'why': 'Add startup expert preloading into the GPU expert cache from an offline ranking table.',
                    'change': {
                        'form_added': 'a preloaded list',
                        'takes': 'a ranking made offline',
                        'takes_from_need': 'N-ranking',
                        'gives': 'what enters and what leaves',
                        'owns_state': 'the ranking',
                    },
                },
                {
                    'node_type': 'expert-cache',
                    'role': 'relied_on',
                    'why': 'Holds preloaded and dynamically cached MoE experts within GPU memory budget.',
                },
            ],
        },
        'arms': {
            'list': [
                {
                    'id': 'reference',
                    'settings': 'Unchanged engine at the pinned revision with GPU expert cache enabled and no startup preloading.',
                },
                {
                    'id': 'changed',
                    'settings': 'Changed engine with startup expert preloading enabled from N-ranking and identical cache budget and sampling settings.',
                },
            ],
            'held_equal': [
                'model checkpoint and prepared engine model files',
                'target hardware and runtime environment',
                'greedy sampling settings (temperature 0, fixed seed)',
            ],
            'recorded_settings': [
                'residency-policy: preloaded expert count per layer and offline ranking digest',
                'expert-cache: GPU cache capacity budget',
            ],
        },
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Provide the source change against the pinned revision adding startup expert preloading into the GPU expert cache.',
                'from': {'origin': 'kind', 'item': 'SOURCE'},
                'deliverable': {'kind': 'source_change'},
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Patch applies cleanly to the pinned revision, compiles cleanly, and passes existing unit tests.',
                    'instrument': 'git apply and engine unit test suite',
                },
            },
            {
                'id': 'O2',
                'form': 'provide',
                'statement': 'Build the changed engine from the pinned revision plus O1 and record an immutable build digest.',
                'from': {'origin': 'kind', 'item': 'BUILD'},
                'deliverable': {'kind': 'build'},
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Engine binary builds cleanly, starts on the target machine, and reports its pinned revision and digest.',
                    'instrument': 'target build toolchain and version probe',
                },
                'depends_on': ['O1'],
            },
            {
                'id': 'O3',
                'form': 'provide',
                'statement': 'Collect comparable ontology evidence files for arms reference and changed covering c-mem and c-equiv.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-mem', 'c-equiv']},
                'arms': ['reference', 'changed'],
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Evidence files for both arms pass ontology validation and record build digest, resolved settings, c-mem, and c-equiv.',
                    'instrument': 'ontology validator and bench harness',
                },
                'depends_on': ['O2', 'N-ranking'],
            },
            {
                'id': 'O4',
                'form': 'bound',
                'statement': 'Startup expert preloading populates the GPU expert cache prior to first request admission on arm changed.',
                'from': {'origin': 'kind', 'item': 'ACTS', 'quote': quote_opt_on},
                'bound': {'relation': 'holds', 'basis': 'absolute'},
                'observe': 'startup preloaded expert count before first request across arms changed and reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'comparison',
                'verdict': {
                    'rule': 'Arm changed reports non-zero preloaded GPU experts at startup while arm reference reports zero.',
                    'instrument': 'engine startup residency counter',
                },
                'depends_on': ['O3', 'N-ranking', 'N-baseline'],
            },
            {
                'id': 'O5',
                'form': 'bound',
                'statement': 'Startup expert preloading does not regress GPU memory budget c-mem relative to arm reference.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'guard'},
                'bound': {
                    'relation': 'no_worse_than_ref',
                    'basis': 'relative_to_ref',
                    'quantity': 'memory_budget',
                    'against': 'arm reference c-mem usage',
                },
                'observe': 'peak GPU allocator memory c-mem across arms changed and reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'measurement',
                'verdict': {
                    'rule': 'Arm changed GPU memory usage does not exceed arm reference beyond repeatability spread.',
                    'instrument': 'GPU allocator memory probe',
                },
                'depends_on': ['O3', 'N-baseline'],
            },
            {
                'id': 'O6',
                'form': 'bound',
                'statement': 'Changes in weight placement and cache contents satisfy behavioral equivalence requirement c-equiv.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-equiv', 'as': 'guard'},
                'bound': {'relation': equiv_relation, 'basis': equiv_basis},
                'observe': 'output equivalence under weight placement and cache residency changes (c-equiv) across arms changed and reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'comparison',
                'verdict': {
                    'rule': 'Greedy output tokens on arm changed match arm reference under placement and cache residency changes.',
                    'instrument': 'deterministic output comparator',
                },
                'depends_on': ['O3', 'N-baseline'],
            },
            {
                'id': 'O7',
                'form': 'invariant',
                'statement': 'Output equivalence between arm changed and arm reference stays within the target allowed transformations floor.',
                'from': {'origin': 'output_level'},
                'observe': 'greedy token and logit agreement between arm changed and arm reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'comparison',
                'verdict': {
                    'rule': 'Output differences stay within the approximate equivalence floor permitted by allowed_transformations.',
                    'instrument': 'deterministic output comparator',
                },
                'depends_on': ['O3', 'N-baseline'],
            },
        ],
        'extra_needs': [
            {
                'id': 'N-ranking',
                'need': 'input',
                'says': 'Offline per-layer MoE expert frequency ranking table for startup preloading.',
                'met': False,
                'owner': 'bench owner',
                'settled_by': 'running offline frequency profiling on the target workload',
            },
        ],
    }


def make_empty_observed_decision(
    req_id: str = 'build-smoke-empty-obs',
    *,
    quote_acts: str = 'add startup cache warmup hook',
    not_observed_reqs: tuple[str, ...] = ('c-mem', 'c-context', 'c-quality', 'c-ttft', 'c-decode', 'c-peak'),
) -> dict[str, Any]:
    """Construct a valid intent.decision/1 where every target requirement is in not_observed (observed == {})."""
    return {
        'schema': 'intent.decision/1',
        'request_id': req_id,
        'written_by': {'agent': 'invariant-test-suite', 'instructions': 'SKILL.md'},
        'objective': {
            'kind': 'change',
            'in_target_terms': {
                'changes': [{'part': 'residency-policy', 'form_added': 'a preloaded list'}],
                'optional': False,
            },
        },
        'scope': {
            'parts': [
                {
                    'node_type': 'residency-policy',
                    'role': 'changed',
                    'why': 'Add a startup cache warmup hook for build and smoke delivery verification.',
                    'change': {
                        'form_added': 'a preloaded list',
                        'takes': 'a ranking made offline',
                        'takes_from_need': 'N-ranking',
                        'gives': 'what enters and what leaves',
                        'owns_state': 'the ranking',
                    },
                },
                {
                    'node_type': 'expert-cache',
                    'role': 'relied_on',
                    'why': 'Holds preloaded experts in GPU fast memory during startup warmup.',
                },
            ],
        },
        'arms': {
            'list': [
                {
                    'id': 'reference',
                    'settings': 'Unchanged engine at the pinned revision with default startup configuration.',
                },
                {
                    'id': 'changed',
                    'settings': 'Changed engine with startup cache warmup enabled from N-ranking and identical remaining configuration.',
                },
            ],
            'held_equal': [
                'target machine hardware and software environment',
                'build flags and greedy sampling configuration',
            ],
            'recorded_settings': [
                'residency-policy: startup warmup mode and ranking table digest',
            ],
        },
        'not_observed': [
            {
                'requirement': rid,
                'because': 'Pure build and startup-hook smoke contract; full target benchmark measurement is deferred to a subsequent evaluation contract.',
            }
            for rid in not_observed_reqs
        ],
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Provide the source change against the pinned revision adding the startup cache warmup hook.',
                'from': {'origin': 'kind', 'item': 'SOURCE'},
                'deliverable': {'kind': 'source_change'},
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Patch applies cleanly to the pinned revision, compiles cleanly, and passes engine unit tests.',
                    'instrument': 'git apply and engine unit test suite',
                },
            },
            {
                'id': 'O2',
                'form': 'provide',
                'statement': 'Build the changed engine for the target machine from the pinned revision plus O1.',
                'from': {'origin': 'kind', 'item': 'BUILD'},
                'deliverable': {'kind': 'build'},
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Runnable binary builds cleanly, starts on the target machine, and reports its pinned revision and build digest.',
                    'instrument': 'target build toolchain and version probe',
                },
                'depends_on': ['O1'],
            },
            {
                'id': 'O3',
                'form': 'provide',
                'statement': 'Provide per-arm smoke verification evidence files for arms reference and changed.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': []},
                'arms': ['reference', 'changed'],
                'judged_by': 'inspection',
                'verdict': {
                    'rule': 'Per-arm smoke evidence files pass ontology validation and record build digest and resolved settings.',
                    'instrument': 'ontology validator and smoke harness',
                },
                'depends_on': ['O2', 'N-ranking'],
            },
            {
                'id': 'O4',
                'form': 'bound',
                'statement': 'The startup cache warmup hook executes on arm changed and populates non-zero cache slots prior to request serving.',
                'from': {'origin': 'kind', 'item': 'ACTS', 'quote': quote_acts},
                'bound': {'relation': 'holds', 'basis': 'absolute'},
                'observe': 'startup warmup execution telemetry across arms changed and reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'comparison',
                'verdict': {
                    'rule': 'Arm changed logs non-zero preloaded expert entries before first request while arm reference logs zero.',
                    'instrument': 'engine startup residency counter',
                },
                'depends_on': ['O3', 'N-ranking', 'N-baseline'],
            },
            {
                'id': 'O5',
                'form': 'invariant',
                'statement': 'Output equivalence between arm changed and arm reference stays within the target allowed transformations floor.',
                'from': {'origin': 'output_level'},
                'observe': 'greedy output comparison between arm changed and arm reference',
                'arms': ['changed', 'reference'],
                'judged_by': 'comparison',
                'verdict': {
                    'withheld': 'U-allowed',
                    'until_then': 'report',
                    'rule_once_decided': 'Observed output equivalence satisfies the target allowed transformations floor.',
                    'instrument': 'deterministic output comparator',
                },
                'depends_on': ['O3', 'N-baseline'],
            },
        ],
        'extra_needs': [
            {
                'id': 'N-ranking',
                'need': 'input',
                'says': 'Offline expert frequency ranking table for startup warmup.',
                'met': False,
                'owner': 'bench owner',
                'settled_by': 'providing an offline expert ranking table',
            },
        ],
    }


# ---------------------------------------------------------------------------
# P1 — Joint Satisfiability & Field-Ownership Separation (I1 + I2)
# ---------------------------------------------------------------------------

DIRTY_MODEL_SOURCE_FILES = (
    'stories260K.gguf',
    'weights.safetensors',
    'moe_cache.cpp',
    'bench.py',
    'run.sh',
)
DIRTY_CLI_FLAGS = (
    '-m /fixture.gguf',
    '-ngl 99',
    '-c 128',
    '-t 2',
    '--ctx-size 16384',
    '--host 127.0.0.1',
    '--port 8080',
)
DIRTY_URLS = ('https://example.org/spec',)
DIRTY_YAML_PHRASES = ('wait_for_report false.', 'key: value', 'ratio 1:4')

ALL_FORBIDDEN_IN_AUTHORED = (
    *DIRTY_MODEL_SOURCE_FILES,
    *DIRTY_CLI_FLAGS,
    *DIRTY_URLS,
)


def _generate_dirty_p1_cases(seed: int = 20261203) -> list[tuple[str, str, str, str]]:
    """Deterministically generate combinatorial dirty-engineering prose cases covering every token family."""
    rng = random.Random(seed)
    cases = []
    # Guarantee every token from every family appears in at least one generated case.
    for idx in range(5):
        fname = DIRTY_MODEL_SOURCE_FILES[idx % len(DIRTY_MODEL_SOURCE_FILES)]
        flag_a = DIRTY_CLI_FLAGS[idx % len(DIRTY_CLI_FLAGS)]
        flag_b = DIRTY_CLI_FLAGS[(idx + 3) % len(DIRTY_CLI_FLAGS)]
        url = DIRTY_URLS[0]
        yaml_phr = DIRTY_YAML_PHRASES[idx % len(DIRTY_YAML_PHRASES)]
        extra_file = rng.choice(DIRTY_MODEL_SOURCE_FILES)
        opt_on_quote = (
            f'startup preloading of top-frequency MoE experts from an offline ranking table '
            f'into the GPU expert cache (launch smoke {flag_a} {flag_b} using {fname})'
        )
        stays_quote = f'while keeping off-mode parity ({yaml_phr} ref {extra_file})'
        req_text = (
            f'Add optional {opt_on_quote} to reduce cold-start and steady-state TTFT '
            f'{stays_quote}; spec link {url}.'
        )
        cases.append((f'combo-{idx}', req_text, opt_on_quote, stays_quote))
    return cases


@pytest.mark.parametrize('case_id,req_text,opt_on_quote,stays_quote', _generate_dirty_p1_cases())
def test_p1_positive_dirty_freetext_and_verbatim_quotes(tmp_path, case_id, req_text, opt_on_quote, stays_quote):
    """I1+I2: Dirty tokens in /objective/request, from.quote, and stays.because_quote MUST pass 0 findings."""
    work = tmp_path / case_id
    g = run_cli('ground', '--text', req_text, '--id', f'p1-{case_id}', '--out-dir', str(work))
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = base_preload_decision(f'p1-{case_id}')
    # Put dirty request substrings into verbatim quote fields ONLY, while keeping authored fields clean.
    dec['scope']['parts'][0]['stays']['because_quote'] = stays_quote
    opt_on = next(o for o in dec['obligations'] if o['from'].get('item') == 'OPT-ON')
    opt_on['from']['quote'] = opt_on_quote
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'verify failed:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout
    assert 'CONTRACT READY' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['objective']['request'] == req_text
    assert contract['scope']['parts'][0]['stays']['because_quote'] == stays_quote
    c_opt_on = next(o for o in contract['obligations'] if o['from'].get('item') == 'OPT-ON')
    assert c_opt_on['from']['quote'] == opt_on_quote


@pytest.mark.parametrize(
    'case_id,notes',
    [
        (
            'flags-and-files',
            [
                'Run smoke server with -m /fixture.gguf -ngl 99 -c 128 -t 2 --ctx-size 16384 --host 127.0.0.1 --port 8080.',
                'Inspect stories260K.gguf, weights.safetensors, moe_cache.cpp, bench.py, and run.sh.',
            ],
        ),
        (
            'urls-and-yaml-hazards',
            [
                'wait_for_report false.',
                'key: value',
                'ratio 1:4',
                'See upstream reference https://example.org/spec for framing.',
            ],
        ),
        (
            'combined-mixed',
            [
                'key: value; ratio 1:4; wait_for_report false.',
                'Launch -m /fixture.gguf --ctx-size 16384 --port 8080 against stories260K.gguf (https://example.org/spec).',
            ],
        ),
    ],
)
def test_p1_positive_structured_task_input_operational_notes(tmp_path, case_id, notes):
    """I1+I2: Dirty tokens and YAML-hazardous phrases in execution_constraints.notes pass & survive verbatim."""
    work = tmp_path / case_id
    task_in = {
        'schema': 'intent.task-input/1',
        'task_id': f'p1-struct-{case_id}',
        'intent': {
            'goal': (
                'Add optional startup preloading of top-frequency MoE experts from an offline '
                'ranking table into the GPU expert cache to reduce cold-start and steady-state TTFT '
                'while keeping off-mode parity (smoke stories260K.gguf --ctx-size 16384 -ngl 99).'
            ),
            'kind_hint': 'change',
            'desired_outcomes': [
                'Verify bench.py and run.sh remain green with ratio 1:4 and key: value.',
            ],
        },
        'anchors': {
            'target_spec': MUSE_TARGET,
            'engine': {'repository': PINNED_REPO, 'revision': PINNED_REV},
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
            'budget': {'max_turns': 120, 'wall_clock_s': 3600},
            'notes': notes,
        },
    }
    in_file = tmp_path / f'{case_id}.json'
    in_file.write_text(json.dumps(task_in, indent=2), encoding='utf-8')

    g = run_cli('ground', '--input', str(in_file), '--out-dir', str(work))
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = base_preload_decision(f'p1-struct-{case_id}')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'verify failed:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['execution_constraints']['operational_notes'] == notes
    assert 'stories260K.gguf' in contract['objective']['request']
    assert 'ratio 1:4' in contract['objective']['request']


def _p1_negative_matrix() -> list[tuple[str, str]]:
    """Every forbidden token tested AND every compiler-authored field tested."""
    authored_fields = (
        'obligations.statement',
        'measurement.arms.settings',
        'scope.parts.why',
        'open.needs.says',
    )
    cases = []
    for idx, token in enumerate(ALL_FORBIDDEN_IN_AUTHORED):
        field = authored_fields[idx % len(authored_fields)]
        cases.append((field, token))
    # Also ensure every authored field is explicitly tested against both a CLI flag and a filename.
    for field in authored_fields:
        pair_flag = (field, '--ctx-size 16384')
        pair_file = (field, 'moe_cache.cpp')
        if pair_flag not in cases:
            cases.append(pair_flag)
        if pair_file not in cases:
            cases.append(pair_file)
    return cases


@pytest.fixture(scope='module')
def baseline_verified_work(tmp_path_factory) -> Path:
    work = tmp_path_factory.mktemp('p1_baseline')
    for fname in ('request.json', 'decision.yaml', 'meta.json'):
        shutil.copy2(PRELOAD / fname, work / fname)
    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'baseline verify failed:\n{v.stdout}\n{v.stderr}'
    return work


@pytest.mark.parametrize('field,token', _p1_negative_matrix())
def test_p1_negative_forbidden_tokens_in_authored_fields_rejected(tmp_path, baseline_verified_work, field, token):
    """I2: Injecting CLI flags, source/model filenames, or URLs into authored fields MUST fail [FORBIDDEN]."""
    contract = copy.deepcopy(load_yaml(baseline_verified_work / 'contract.yaml'))
    if field == 'obligations.statement':
        contract['obligations'][0]['statement'] += f' (using {token})'
        expected_prefix = '/obligations/0/statement'
    elif field == 'measurement.arms.settings':
        contract['measurement']['arms'][1]['settings'] += f' with {token}'
        expected_prefix = '/measurement/arms/1/settings'
    elif field == 'scope.parts.why':
        contract['scope']['parts'][0]['why'] += f' touching {token}'
        expected_prefix = '/scope/parts/0/why'
    elif field == 'open.needs.says':
        contract['open']['needs'][0]['says'] += f' via {token}'
        expected_prefix = '/open/needs/0/says'
    else:
        raise ValueError(field)

    tampered = tmp_path / 'contract.yaml'
    out_chk = tmp_path / 'check.txt'
    dump_yaml(tampered, contract)

    res = run_check_core(baseline_verified_work / 'request.json', tampered, out_chk)
    assert res.returncode != 0, f'Expected [FORBIDDEN] for {token!r} in {field}, got exit 0:\n{res.stdout}'
    assert '[FORBIDDEN]' in res.stdout, f'Expected [FORBIDDEN] tag, got:\n{res.stdout}'
    assert expected_prefix in res.stdout, f'Expected {expected_prefix} in findings:\n{res.stdout}'


# ---------------------------------------------------------------------------
# P2 — Unfixable-Gate Fail-Fast at Round 0 (I1)
# ---------------------------------------------------------------------------

P2_HOST_PATHS = (
    '/home/alice/model.gguf',
    '/Users/bob/src',
    '/tmp/run/a.txt',
    '/mnt/data/x',
    '/var/log/y',
    '~/weights.gguf',
    r'/home\alice\x',
    r'C:\Users\dev\a.txt',
    'D:/work/repo',
    r'\\fileserver\share\model.gguf',
    'error:/home/alice/secret.md',
    'file:///home/alice/secret.md',
)


def _p2_ground_cases() -> list[tuple[str, str]]:
    contexts = ('description', 'notes', 'desired_outcomes', 'resource_note')
    return [(hp, contexts[i % len(contexts)]) for i, hp in enumerate(P2_HOST_PATHS)]


@pytest.mark.parametrize('host_path,context', _p2_ground_cases())
def test_p2_ground_fails_fast_on_host_paths(tmp_path, host_path, context):
    """I1: Real OS host paths in any prose field MUST fail ground immediately with clean [ERROR] naming field."""
    work = tmp_path / 'out'
    if context == 'description':
        proc = run_cli(
            'ground',
            '--text', f'Load checkpoint from {host_path} and preload hot experts.',
            '--id', 'p2-desc',
            '--out-dir', str(work),
        )
        expected_field = 'description'
    else:
        dummy_doc = tmp_path / 'note.md'
        dummy_doc.write_text('# Spec\nKeep cache evictable.\n', encoding='utf-8')
        task_in: dict[str, Any] = {
            'schema': 'intent.task-input/1',
            'task_id': f'p2-{context.replace("_", "-")}',
            'intent': {
                'goal': 'Add optional startup expert preloading into the GPU expert cache.',
                'desired_outcomes': (
                    [f'Save trace into {host_path}']
                    if context == 'desired_outcomes'
                    else ['Keep off-mode parity.']
                ),
            },
            'anchors': {
                'target_spec': MUSE_TARGET,
                'engine': {'repository': PINNED_REPO, 'revision': PINNED_REV},
            },
        }
        if context == 'notes':
            task_in['execution_constraints'] = {'notes': [f'Checkpoint stored at {host_path}']}
            expected_field = 'execution_constraints.notes[0]'
        elif context == 'desired_outcomes':
            expected_field = 'intent.desired_outcomes[0]'
        elif context == 'resource_note':
            task_in['resources'] = {
                'documents': [
                    {'id': 'doc-note', 'path': str(dummy_doc), 'role': 'reference', 'note': f'Origin {host_path}'}
                ],
            }
            expected_field = 'resources.documents[0].note'
        else:
            raise ValueError(context)

        in_file = tmp_path / 'task.json'
        in_file.write_text(json.dumps(task_in, indent=2), encoding='utf-8')
        proc = run_cli('ground', '--input', str(in_file), '--out-dir', str(work))

    combined = (proc.stdout or '') + '\n' + (proc.stderr or '')
    assert proc.returncode != 0, f'Expected ground to reject host path {host_path!r} in {context}, got exit 0'
    assert '[ERROR]' in (proc.stderr or ''), f'Expected clean [ERROR] on stderr, got:\n{combined}'
    assert expected_field in combined, f'Expected offending field {expected_field!r} in error:\n{combined}'
    assert 'Traceback (most recent call last):' not in combined


@pytest.mark.parametrize(
    'host_path,mode',
    [
        ('/home/alice/model.gguf', 'text'),
        (r'C:\Users\dev\a.txt', 'task_input_notes'),
        ('file:///home/alice/secret.md', 'doc_note'),
        (r'\\fileserver\share\model.gguf', 'text'),
    ],
)
def test_p2_compile_intent_fails_at_round_zero_with_zero_llm_calls(tmp_path, host_path, mode):
    """I1: compile_intent MUST fail at Round 0 with spy.call_count == 0 on host-path inputs."""
    calls: list[tuple[str, str]] = []

    async def spy(prompt: str, system: str) -> dict[str, str]:
        calls.append((prompt, system))
        return {'text': 'schema: intent.decision/1\n'}

    run_dir = tmp_path / 'run'
    if mode == 'text':
        status = asyncio.run(
            compiler.compile_intent(f'Use local weights {host_path} for preload.', run_dir, invoke=spy, rounds=3)
        )
    elif mode == 'task_input_notes':
        payload = {
            'schema': 'intent.task-input/1',
            'task_id': 'p2-round0-notes',
            'intent': {'goal': 'Add optional startup expert preloading.'},
            'anchors': {
                'target_spec': MUSE_TARGET,
                'engine': {'repository': PINNED_REPO, 'revision': PINNED_REV},
            },
            'execution_constraints': {'notes': [f'Mirror at {host_path}']},
        }
        status = asyncio.run(compiler.compile_intent(payload, run_dir, invoke=spy, rounds=3))
    elif mode == 'doc_note':
        doc_file = tmp_path / 'design.md'
        doc_file.write_text('# Note\nKeep entries evictable.\n', encoding='utf-8')
        status = asyncio.run(
            compiler.compile_intent(
                'Add optional startup expert preloading.',
                run_dir,
                docs=[{'path': doc_file, 'role': 'design_spec', 'note': f'Exported from {host_path}'}],
                invoke=spy,
                rounds=3,
            )
        )
    else:
        raise ValueError(mode)

    assert status['state'] == 'failed', status
    assert status.get('round', 0) == 0, status
    assert len(calls) == 0, f'Expected 0 LLM calls on Round-0 host-path rejection, got {len(calls)}'


@pytest.mark.parametrize('mixed_slash_path', [r'/Users\bob\src', r'/var\log\y'])
def test_p2_host_path_mixed_slash_parity_across_compiler_and_redactor(tmp_path, mixed_slash_path):
    """I1+I5 parity: Mixed-slash OS roots caught by _HOST_PATH MUST also be rejected by ground_core/check_core."""
    assert compiler._HOST_PATH.search(mixed_slash_path) is not None
    proc = run_cli(
        'ground',
        '--text', f'Read weights from {mixed_slash_path} before preload.',
        '--id', 'p2-mixed-slash',
        '--out-dir', str(tmp_path / 'out'),
    )
    assert proc.returncode != 0, (
        f'Counterexample: compiler._HOST_PATH catches {mixed_slash_path!r} but '
        f'intent_compile.py ground (check_core.host_path_pattern) let it through with exit 0!'
    )


# ---------------------------------------------------------------------------
# P3 — Security Filter Precision & YAML Integrity (I5)
# ---------------------------------------------------------------------------

NON_HOST_SLASH_EXPRESSIONS = (
    '/v1/chat/completions',
    '/api/factory/intent/runs',
    '-m /fixture.gguf',
    '/workspace/out',
    '50 ms /token',
    '273 GB/s',
    'compare on /off arms',
    'layers/experts',
    'ratio 1:4',
    '~128 GB',
)


@pytest.mark.parametrize('expr', NON_HOST_SLASH_EXPRESSIONS)
def test_p3_non_host_slash_expressions_not_redacted(expr):
    """I5: Non-host slash expressions, container args, units, and ratios MUST NOT trigger _HOST_PATH."""
    assert compiler._HOST_PATH.search(expr) is None, f'False positive _HOST_PATH match on {expr!r}'
    assert compiler.public_value(expr) == expr
    nested = {'note': f'Context: {expr} (ok)', 'items': [expr]}
    assert compiler.public_value(nested) == nested


@pytest.mark.parametrize('host_path', P2_HOST_PATHS)
def test_p3_all_p2_host_paths_caught_by_redactor(host_path):
    """I5: Every P2 host path MUST be caught and redacted by _HOST_PATH / public_value()."""
    assert compiler._HOST_PATH.search(host_path) is not None, f'Missed host path {host_path!r}'
    redacted = compiler.public_value(f'prefix {host_path} suffix')
    assert '<local-path>' in redacted
    assert host_path not in redacted


def test_p3_http_contract_roundtrip_preserves_yaml_and_non_host_expressions(tmp_path):
    """I5: Stage-1 HTTP GET /contract.yaml stays byte-valid YAML matching verified contract on disk."""
    req_desc = (
        'Add optional startup preloading of top-frequency MoE experts from an offline ranking table '
        'into the GPU expert cache to reduce cold-start and steady-state TTFT while keeping off-mode parity. '
        + ' | '.join(NON_HOST_SLASH_EXPRESSIONS)
    )
    decision_yaml = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': decision_yaml}

    payload = {
        'input_json': {
            'schema': 'intent.task-input/1',
            'task_id': 'p3-slash-roundtrip',
            'intent': {'goal': req_desc},
            'anchors': {
                'target_spec': MUSE_TARGET,
                'engine': {'repository': PINNED_REPO, 'revision': PINNED_REV},
            },
            'execution_constraints': {
                'notes': list(NON_HOST_SLASH_EXPRESSIONS),
            },
        },
    }

    with client_for(tmp_path, invoke=invoke) as client:
        resp = client.post(RUNS, json=payload, headers=ORIGIN)
        assert resp.status_code == 202, resp.text
        run_id = resp.json()['id']
        detail = poll_run(client, run_id)
        assert detail['status']['state'] == 'succeeded', detail['status']
        assert detail['planner_compatible'] is True

        disk_contract = (tmp_path / run_id / 'contract.yaml').read_text(encoding='utf-8')
        http_resp = client.get(f'{RUNS}/{run_id}/contract.yaml')
        assert http_resp.status_code == 200, http_resp.text
        assert http_resp.text == disk_contract

        parsed = yaml.safe_load(http_resp.text)
        assert isinstance(parsed, dict) and parsed.get('schema') == 'intent.contract/2'
        assert parsed['objective']['request'] == req_desc
        assert parsed['execution_constraints']['operational_notes'] == list(NON_HOST_SLASH_EXPRESSIONS)
        for expr in NON_HOST_SLASH_EXPRESSIONS:
            assert expr in http_resp.text
            assert '<local-path>' not in http_resp.text


def test_p3_legacy_contract_scalar_redaction_preserves_yaml_integrity(tmp_path):
    """I5: Redacting a legacy contract with an embedded host path must keep valid YAML quoting (no EOL truncation)."""
    run_id = compiler.new_intent_id()
    run_dir = tmp_path / run_id
    run_dir.mkdir(parents=True)
    (run_dir / 'status.json').write_text(json.dumps({'state': 'succeeded', 'created': time.time()}), encoding='utf-8')
    legacy_contract = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'legacy-redaction', 'version': 1, 'state': 'draft'},
        'objective': {
            'kind': 'change',
            'request': 'Compare /v1/chat/completions at 273 GB/s after loading /home/alice/model.gguf and keep on /off parity.',
        },
    }
    dump_yaml(run_dir / 'contract.yaml', legacy_contract)

    with client_for(tmp_path) as client:
        resp = client.get(f'{RUNS}/{run_id}/contract.yaml')
        assert resp.status_code == 200, resp.text
        parsed = yaml.safe_load(resp.text)
        req_out = parsed['objective']['request']
        assert '/home/alice/model.gguf' not in req_out
        assert '<local-path>' in req_out
        # Trailing text after the host path MUST survive (not truncated to EOL).
        assert 'and keep on /off parity.' in req_out
        assert '/v1/chat/completions' in req_out
        assert '273 GB/s' in req_out


# ---------------------------------------------------------------------------
# P4 — Target Agnosticism, behavior Requirements & Static Anti-Overfitting Gate (I6)
# ---------------------------------------------------------------------------

DISCOVERED_TARGETS = discover_ontology_targets()


def test_p4_targets_discovered_dynamically():
    """I6: Dynamic target discovery finds all registered ontology targets (never hardcoded)."""
    ids = [tid for tid, _ in DISCOVERED_TARGETS]
    assert len(ids) >= 2, f'Expected >=2 targets under {ONTO_DIR}, found {ids}'
    assert MUSE_TARGET in ids
    assert QWEN_TARGET in ids


@pytest.mark.parametrize('target_id,_path', DISCOVERED_TARGETS, ids=[t[0] for t in DISCOVERED_TARGETS])
def test_p4_every_discovered_target_passes_doctor_and_ground(tmp_path, target_id, _path):
    """I6: Every ontology target MUST pass doctor (READY) and ground without KeyError: 'quantity'."""
    doc_proc = run_cli('doctor', '--target', target_id)
    assert doc_proc.returncode == 0, f'doctor failed for {target_id}:\n{doc_proc.stdout}\n{doc_proc.stderr}'
    lines = [ln.strip() for ln in doc_proc.stdout.splitlines() if ln.strip()]
    assert lines and lines[-1] == 'READY', doc_proc.stdout

    work = tmp_path / re.sub(r'[^a-z0-9]+', '-', target_id).strip('-')
    grd_proc = run_cli(
        'ground',
        '--target', target_id,
        '--text', 'Add optional startup expert preloading into fast GPU cache.',
        '--id', 'p4-target-smoke',
        '--out-dir', str(work),
    )
    combined = (grd_proc.stdout or '') + '\n' + (grd_proc.stderr or '')
    assert grd_proc.returncode == 0, f'ground failed for {target_id}:\n{combined}'
    assert "KeyError" not in combined
    assert 'Traceback (most recent call last):' not in combined
    assert (work / 'ground.yaml').is_file()
    pkt = load_yaml(work / 'ground.yaml')
    assert pkt['pins']['target_spec'] == target_id


def test_p4_behavior_requirement_holds_passes_verify(tmp_path):
    """I6: c-equiv (behavior requirement) on spec/qwen-flash-on-pc/target passes with relation=holds, basis=absolute."""
    work = tmp_path / 'qwen-ok'
    req_text = 'Add startup expert preloading into fast GPU cache while preserving c-equiv behavior.'
    g = run_cli('ground', '--target', QWEN_TARGET, '--text', req_text, '--id', 'qwen-behavior-ok', '--out-dir', str(work))
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = make_qwen_behavior_decision('qwen-behavior-ok', equiv_relation='holds', equiv_basis='absolute')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'verify failed:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['measurement']['observed']['c-equiv']['quantity'] == 'behavior'
    assert contract['measurement']['observed']['c-equiv']['kind'] == 'behavior'
    assert contract['measurement']['observed']['c-equiv']['polarity'] == 'none'


@pytest.mark.parametrize(
    'relation,basis',
    [
        ('at_most', 'absolute'),
        ('below_ref', 'relative_to_ref'),
        ('at_least', 'absolute'),
        ('no_worse_than_ref', 'relative_to_ref'),
    ],
)
def test_p4_behavior_requirement_numeric_relation_fails_direction(tmp_path, relation, basis):
    """I6: Numeric relation on a behavior requirement (c-equiv) MUST fail check_core.py with [DIRECTION]."""
    slug = f'qwen-{relation.replace("_", "-")}'
    work = tmp_path / slug
    req_text = 'Add startup expert preloading into fast GPU cache while preserving c-equiv behavior.'
    g = run_cli('ground', '--target', QWEN_TARGET, '--text', req_text, '--id', slug, '--out-dir', str(work))
    assert g.returncode == 0, g.stderr

    dec = make_qwen_behavior_decision(slug, equiv_relation=relation, equiv_basis=basis)
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    combined = (v.stdout or '') + '\n' + (v.stderr or '')
    assert v.returncode != 0, f'Expected [DIRECTION] failure for {relation} on behavior req c-equiv:\n{combined}'
    assert '[DIRECTION]' in combined, combined


@pytest.mark.parametrize('script_name', ('ground_core.py', 'assemble_core.py', 'check_core.py'))
def test_p4_static_anti_overfitting_audit_generic_compiler_scripts(script_name):
    """I6: Zero hardcoded Muse requirement IDs or model names in generic compiler scripts."""
    path = SCRIPTS_DIR / script_name
    source = path.read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(path))

    forbidden_req_ids = ('c-mem', 'c-quality', 'c-context')
    forbidden_models = ('muse', 'mimo', 'stories260k')

    # AST string constant scan
    literal_hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            low = node.value.lower()
            for tok in (*forbidden_req_ids, *forbidden_models):
                if re.search(rf'(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])', low):
                    literal_hits.append((getattr(node, 'lineno', 0), tok, node.value[:80]))

    # Whole-file regex scan (catches comments and identifiers too)
    regex_hits: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(source.splitlines(), 1):
        low = line.lower()
        for tok in (*forbidden_req_ids, *forbidden_models):
            if re.search(rf'(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])', low):
                regex_hits.append((lineno, tok, line.strip()[:100]))

    assert not literal_hits, f'{script_name} has hardcoded literals: {literal_hits}'
    assert not regex_hits, f'{script_name} has hardcoded tokens: {regex_hits}'


# ---------------------------------------------------------------------------
# P5 — Retry-Round Isolation, Error Deduplication & Atomic Publication (I4)
# ---------------------------------------------------------------------------

def _finding_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if re.match(r'^\[[A-Z_]+\]\s+/', ln.strip())]


def test_p5_verify_fail_then_assemble_fail_then_pass_isolation_and_dedup(tmp_path):
    """I4: Round-2 [ASSEMBLE-ERROR] must not leak Round-1 check.txt; findings appear once; undefined IDs hint canonical IDs."""
    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    dec_r1 = base_preload_decision('p5-iso')
    dec_r1['obligations'][0]['statement'] += ' using --ctx-size 16384'

    dec_r2 = base_preload_decision('p5-iso')
    dec_r2['obligations'][0]['depends_on'] = ['N-nonexistent-widget']

    dec_r3 = base_preload_decision('p5-iso')

    replies = iter([
        yaml.safe_dump(dec_r1, sort_keys=False, allow_unicode=True),
        yaml.safe_dump(dec_r2, sort_keys=False, allow_unicode=True),
        yaml.safe_dump(dec_r3, sort_keys=False, allow_unicode=True),
    ])
    prompts: list[str] = []

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        prompts.append(prompt)
        return {'text': next(replies)}

    run_dir = tmp_path / 'run-iso'
    status = asyncio.run(compiler.compile_intent(req_desc, run_dir, slug='p5-iso', rounds=3, invoke=invoke))
    assert status['state'] == 'succeeded', status
    assert status['planner_compatible'] is True
    assert len(prompts) == 3

    # Round 1: check_core.py failed with [FORBIDDEN], each finding line appears EXACTLY ONCE
    r1_res = json.loads((run_dir / 'rounds' / '1' / 'result.json').read_text(encoding='utf-8'))
    assert r1_res['passed'] is False
    r1_findings = _finding_lines(r1_res['errors'])
    assert r1_findings and any('[FORBIDDEN]' in ln for ln in r1_findings), r1_res['errors']
    assert len(r1_findings) == len(set(r1_findings)), f'Duplicated findings in Round 1:\n{r1_res["errors"]}'

    # Round 2: assemble_contract failed with [ASSEMBLE-ERROR], zero leakage of Round 1 check.txt
    r2_res = json.loads((run_dir / 'rounds' / '2' / 'result.json').read_text(encoding='utf-8'))
    assert r2_res['passed'] is False
    assert '[ASSEMBLE-ERROR]' in r2_res['errors']
    assert 'N-nonexistent-widget' in r2_res['errors']
    assert 'Canonical IDs for this target:' in r2_res['errors']
    assert 'extra_needs' in r2_res['errors'] and 'extra_undecided' in r2_res['errors']
    assert '[FORBIDDEN]' not in r2_res['errors']
    assert '--ctx-size 16384' not in r2_res['errors']
    assert not (run_dir / 'rounds' / '2' / 'check.txt').exists()

    # Check footage.jsonl Round 2 event also has zero stale Round 1 findings
    round_events = [e for e in footage.read_footage(run_dir) if e.get('event') == 'intent.round_evaluated']
    r2_ev = next(e for e in round_events if e.get('round') == 2)
    r2_findings = str((r2_ev.get('payload') or {}).get('findings', ''))
    assert '[ASSEMBLE-ERROR]' in r2_findings
    assert '[FORBIDDEN]' not in r2_findings
    assert '--ctx-size 16384' not in r2_findings

    # Round 3 retry prompt must carry Round 2's [ASSEMBLE-ERROR], NOT Round 1's stale [FORBIDDEN]
    assert '[ASSEMBLE-ERROR]' in prompts[2]
    assert '[FORBIDDEN]' not in prompts[2]
    assert '--ctx-size 16384' not in prompts[2]


def test_p5_verify_fail_then_verify_fail_isolated_and_deduplicated(tmp_path):
    """I4: Sequential verify failures isolate per-round check.txt and never duplicate finding lines."""
    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    dec_r1 = base_preload_decision('p5-vv')
    dec_r1['obligations'][0]['statement'] += ' via --port 8080'

    dec_r2 = base_preload_decision('p5-vv')
    dec_r2['scope']['parts'][0]['why'] += ' editing moe_cache.cpp'

    replies = iter([
        yaml.safe_dump(dec_r1, sort_keys=False, allow_unicode=True),
        yaml.safe_dump(dec_r2, sort_keys=False, allow_unicode=True),
    ])

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': next(replies)}

    run_dir = tmp_path / 'run-vv'
    status = asyncio.run(compiler.compile_intent(req_desc, run_dir, slug='p5-vv', rounds=2, invoke=invoke))
    assert status['state'] == 'failed'

    r1_err = json.loads((run_dir / 'rounds' / '1' / 'result.json').read_text(encoding='utf-8'))['errors']
    r2_err = json.loads((run_dir / 'rounds' / '2' / 'result.json').read_text(encoding='utf-8'))['errors']

    r1_lines = _finding_lines(r1_err)
    r2_lines = _finding_lines(r2_err)
    assert r1_lines and len(r1_lines) == len(set(r1_lines)), f'Duplicated R1 findings:\n{r1_err}'
    assert r2_lines and len(r2_lines) == len(set(r2_lines)), f'Duplicated R2 findings:\n{r2_err}'
    assert '--port' in r1_err and 'moe_cache.cpp' not in r1_err
    assert 'moe_cache.cpp' in r2_err and '--port' not in r2_err


def test_p5_failed_run_never_exposes_contract_yaml_or_planner_compatible(tmp_path):
    """I4: Failed run returns HTTP 404 for contract.yaml and planner_compatible=False even if unverified contract exists on disk."""
    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    bad_dec = base_preload_decision('p5-atomic')
    bad_dec['obligations'][0]['statement'] += ' via bench.py'
    bad_yaml = yaml.safe_dump(bad_dec, sort_keys=False, allow_unicode=True)

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': bad_yaml}

    with client_for(tmp_path, invoke=invoke) as client:
        resp = client.post(RUNS, json={'text': req_desc, 'slug': 'p5-atomic'}, headers=ORIGIN)
        assert resp.status_code == 202, resp.text
        run_id = resp.json()['id']
        detail = poll_run(client, run_id)
        assert detail['status']['state'] == 'failed'
        assert detail['planner_compatible'] is False
        assert detail['contract_yaml'] is None
        assert not (tmp_path / run_id / 'contract.yaml').exists()
        assert client.get(f'{RUNS}/{run_id}/contract.yaml').status_code == 404

        # Even if an unverified contract.yaml were somehow present on disk while state='failed',
        # HTTP MUST still refuse to serve it (404) and report planner_compatible=False.
        shutil.copy2(PRELOAD / 'contract.yaml', tmp_path / run_id / 'contract.yaml')
        assert client.get(f'{RUNS}/{run_id}/contract.yaml').status_code == 404
        detail_after = client.get(f'{RUNS}/{run_id}').json()
        assert detail_after['planner_compatible'] is False
        assert detail_after['contract_yaml'] is None


# ---------------------------------------------------------------------------
# P6 — HTTP Input Robustness, Tool-Loop Edge Cases & Windows Long Paths (I5)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    'name_a,name_b',
    [
        ('doc 1.md', 'doc_1.md'),
        ('spec (v1).md', 'spec [v1].md'),
    ],
)
def test_p6_colliding_sanitized_upload_filenames_succeed_with_suffixing(tmp_path, name_a, name_b):
    """I5: Colliding sanitized upload filenames MUST return HTTP 202 with deterministic suffixing, not 400."""
    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    dec_yaml = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': dec_yaml}

    payload = {
        'text': req_desc,
        'docs': [
            {'filename': name_a, 'content': '# Doc A\nKeep entries evictable.\n'},
            {'filename': name_b, 'content': '# Doc B\nDefault switch is off.\n'},
        ],
    }
    with client_for(tmp_path, invoke=invoke) as client:
        resp = client.post(RUNS, json=payload, headers=ORIGIN)
        assert resp.status_code == 202, f'Expected 202 for colliding names ({name_a}, {name_b}), got {resp.status_code}: {resp.text}'
        run_id = resp.json()['id']
        detail = poll_run(client, run_id)
        assert detail['status']['state'] == 'succeeded', detail['status']

        staged = sorted(p.name for p in (tmp_path / run_id / 'uploads' / 'docs').iterdir())
        assert len(staged) == 2 and any(name.endswith('-2.md') for name in staged), staged
        doc_ids = [d['id'] for d in detail['workspace_resources']['documents']]
        assert len(doc_ids) == 2 and len(set(doc_ids)) == 2


@pytest.mark.parametrize('blank', [None, '', '   '], ids=['null', 'empty', 'spaces'])
def test_p6_optional_http_fields_blank_or_null_treated_as_omitted(tmp_path, blank):
    """I5: Optional HTTP fields set to null, '', or '   ' MUST be treated as omitted (HTTP 202, not 400)."""
    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    dec_yaml = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': dec_yaml}

    # Case 1: top-level optional fields blank/null and docs/datasets null
    payload_null_lists = {
        'text': req_desc,
        'id': blank,
        'slug': blank,
        'target': blank,
        'repo': blank,
        'revision': blank,
        'task_dir': blank,
        'code_dir': blank,
        'docs': None,
        'datasets': None,
    }
    # Case 2: nested resource optional fields (id, role, satisfies_need, note) blank/null
    payload_item_blanks = {
        'text': req_desc,
        'slug': blank,
        'target': blank,
        'docs': [
            {'filename': 'spec.md', 'content': '# Spec\nEvictable cache.\n', 'id': blank, 'role': blank, 'note': blank}
        ],
        'datasets': [
            {
                'filename': 'rank.json',
                'content': '{"is_smoke_fixture": true, "layers": []}',
                'id': blank,
                'role': blank,
                'satisfies_need': blank,
                'note': blank,
            }
        ],
    }

    with client_for(tmp_path / 'r1', invoke=invoke) as client:
        resp = client.post(RUNS, json=payload_null_lists, headers=ORIGIN)
        assert resp.status_code == 202, resp.text
        detail = poll_run(client, resp.json()['id'])
        assert detail['status']['state'] == 'succeeded', detail['status']

    with client_for(tmp_path / 'r2', invoke=invoke) as client:
        resp = client.post(RUNS, json=payload_item_blanks, headers=ORIGIN)
        assert resp.status_code == 202, resp.text
        detail = poll_run(client, resp.json()['id'])
        assert detail['status']['state'] == 'succeeded', detail['status']


def test_p6_invalid_satisfies_need_returns_400_naming_pattern(tmp_path):
    """I5: Invalid satisfies_need='ranking' MUST return HTTP 400 explicitly naming N-[a-z0-9-]+."""
    with client_for(tmp_path) as client:
        resp = client.post(
            RUNS,
            headers=ORIGIN,
            json={
                'text': 'Add startup expert preloading.',
                'datasets': [
                    {
                        'filename': 'ranking.json',
                        'role': 'calibration_ranking',
                        'satisfies_need': 'ranking',
                        'content': '{"layers": []}',
                    }
                ],
            },
        )
        assert resp.status_code == 400, resp.text
        assert 'N-[a-z0-9-]+' in resp.text


def test_p6_tool_loop_null_slice_chunk_list_and_duplicate_inspect_types(tmp_path):
    """I5: read_doc handles null offset/limit & list chunk; repeated inspect_types changes prompt with notice."""
    quote = 'Keep startup preloaded entries evictable under pressure.'
    long_doc = '# Policy\n\n## Section 1\n' + (quote + '\n') * 350 + '\n## Section 2\n' + (quote + '\n') * 350
    doc_path = tmp_path / 'long_policy.md'
    doc_path.write_text(long_doc, encoding='utf-8')

    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    dec_yaml = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')
    digest = {
        'schema': 'intent.resource-digest/1',
        'doc_id': 'policy',
        'template': 'spec_constraints',
        'chunks_covered': ['C1'],
        'items': [
            {
                'chunk_id': 'C1',
                'locator': 'S1: Policy',
                'category': 'policy_decision',
                'statement': quote,
                'verbatim_quote': quote,
            }
        ],
    }

    actions = iter([
        json.dumps({'read_doc': {'doc_id': 'policy', 'offset': None, 'limit': None}}),
        json.dumps({'read_doc': {'doc_id': 'policy', 'chunk': ['C1', 'C2']}}),
        json.dumps({'inspect_types': ['expert-cache']}),
        json.dumps({'check_digest': digest, 'strict': False}),
        dec_yaml,
    ])
    prompts: list[str] = []

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        prompts.append(prompt)
        return {'text': next(actions)}

    run_dir = tmp_path / 'tool-run'
    status = asyncio.run(
        compiler.compile_intent(
            req_desc,
            run_dir,
            docs=[{'id': 'policy', 'role': 'design_spec', 'path': doc_path}],
            rounds=1,
            invoke=invoke,
        )
    )
    assert status['state'] == 'succeeded', status

    rec = json.loads((run_dir / 'intent-record.json').read_text(encoding='utf-8'))
    calls = rec['tool_calls']
    assert [c['kind'] for c in calls] == ['read_doc', 'read_doc', 'inspect_types', 'check_digest']
    assert all(c['ok'] for c in calls), calls
    # read_doc with offset=None, limit=None must not pass --offset=None
    assert '--offset' not in calls[0]['args_summary'] and '--limit' not in calls[0]['args_summary']
    # read_doc with chunk=['C1', 'C2'] joined cleanly
    assert '--chunk=C1,C2' in calls[1]['args_summary']
    assert '=== policy C1' in prompts[2] and '=== policy C2' in prompts[2]
    # Repeated inspect_types for already-inspected 'expert-cache' must update tool_context so prompt changes
    assert prompts[3] != prompts[2]
    assert 'Definitions already in prompt' in prompts[3]


def test_p6_non_git_code_dir_deep_windows_long_path(tmp_path):
    """I5: Non-git code_dir with deeply nested path (>260 chars on Windows) grounds cleanly without leaking \\\\?\\."""
    code_root = tmp_path / 'deep-code-dir'
    code_root.mkdir()
    try:
        # Build nested subdirectories so full path comfortably exceeds 270 characters.
        deep = _extended_path(code_root)
        while len(str(deep)) < 280:
            deep = deep / ('nested_segment_' + 'x' * 24)
        deep.mkdir(parents=True, exist_ok=True)
        (deep / 'kernel.c').write_text('int preload_stub(void) { return 0; }\n', encoding='utf-8')

        work = tmp_path / 'out'
        proc = run_cli(
            'ground',
            '--text', 'Add optional startup expert preloading.',
            '--code-dir', f'code-deep:local_project={code_root}',
            '--id', 'p6-long-path',
            '--out-dir', str(work),
        )
        assert proc.returncode == 0, f'ground failed on >260-char code_dir:\n{proc.stdout}\n{proc.stderr}'

        req_text = (work / 'request.json').read_text(encoding='utf-8')
        grd_text = (work / 'ground.yaml').read_text(encoding='utf-8')
        meta_text = (work / 'meta.json').read_text(encoding='utf-8')
        for label, body in (('request.json', req_text), ('ground.yaml', grd_text), ('meta.json', meta_text)):
            assert '\\\\?\\' not in body and '\\?\\' not in body, f'Extended path prefix leaked into {label}'

        cd = json.loads(req_text)['workspace_resources']['code_dir']
        assert cd['is_git'] is False
        assert cd['file_count'] == 1
        assert re.fullmatch(r'[0-9a-f]{64}', cd['manifest_sha256'])
    finally:
        _extended_rmtree(code_root)


def test_p6_unexpected_cli_errors_emit_single_error_line_without_traceback(tmp_path):
    """I5: Unexpected CLI errors MUST emit a clean single [ERROR] line, never a raw Python traceback."""
    # Case 1: ground with a JSON array instead of an object (triggers unexpected AttributeError)
    bad_json = tmp_path / 'array.json'
    bad_json.write_text('[1, 2, 3]\n', encoding='utf-8')
    g = run_cli('ground', '--input', str(bad_json), '--out-dir', str(tmp_path / 'g-out'))
    assert g.returncode != 0
    err_lines = [ln for ln in (g.stderr or '').splitlines() if ln.strip()]
    assert len(err_lines) == 1 and err_lines[0].startswith('[ERROR]'), f'Unexpected stderr:\n{g.stderr}'
    assert 'Traceback (most recent call last):' not in (g.stdout + g.stderr)

    # Case 2: verify with malformed YAML in decision.yaml (triggers unexpected yaml.YAMLError)
    v_work = tmp_path / 'v-out'
    v_work.mkdir()
    shutil.copy2(PRELOAD / 'request.json', v_work / 'request.json')
    (v_work / 'decision.yaml').write_text('schema: [unclosed\n', encoding='utf-8')
    v = run_cli('verify', '--work-dir', str(v_work))
    assert v.returncode != 0
    v_err_lines = [ln for ln in (v.stderr or '').splitlines() if ln.strip()]
    assert len(v_err_lines) == 1 and v_err_lines[0].startswith('[ERROR]'), f'Unexpected stderr:\n{v.stderr}'
    assert 'Traceback (most recent call last):' not in (v.stdout + v.stderr)


# ---------------------------------------------------------------------------
# P7 — Cross-Stage Seam Monotonicity Probe (I3)
# ---------------------------------------------------------------------------

def test_p7_seam_empty_observed_build_smoke(tmp_path):
    """I3: Verified contract with measurement.observed={} passes 16/16 compiler checks; probe Planner intake."""
    work = tmp_path / 'smoke-empty'
    req_text = 'Add startup cache warmup hook for build and smoke verification.'
    g = run_cli('ground', '--text', req_text, '--id', 'p7-empty-obs', '--out-dir', str(work))
    assert g.returncode == 0, g.stderr

    dec = make_empty_observed_decision('p7-empty-obs', quote_acts='Add startup cache warmup hook')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'Intent Compiler rejected empty-observed smoke:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['measurement']['observed'] == {}
    assert req.problems(contract) == []


def test_p7_seam_multi_resource_workspace_resources_accepted_by_planner(tmp_path):
    """I3: Multi-resource contract (documents + smoke_only dataset + code_dir) passes Intent Compiler AND Planner."""
    work = tmp_path / 'multi-res'
    code_dir = tmp_path / 'local_engine'
    code_dir.mkdir()
    (code_dir / 'README.md').write_text('Local engine snapshot\n', encoding='utf-8')
    doc_file = tmp_path / 'preload-note.md'
    doc_file.write_text('# Preload Note\nKeep startup entries evictable.\n', encoding='utf-8')

    req_desc = load_yaml(PRELOAD / 'request.json')['description']
    g = run_cli(
        'ground',
        '--text', req_desc,
        '--id', 'p7-multi-res',
        '--revision', PINNED_REV,
        '--doc', f'doc-note:design_spec={doc_file}',
        '--dataset', f'ds-ranking:calibration_ranking:N-ranking={DEMO / "datasets" / "expert-ranking-smoke.json"}',
        '--code-dir', f'code-local:local_project={code_dir}',
        '--out-dir', str(work),
    )
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = base_preload_decision('p7-multi-res')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'verify failed:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    ws_res = contract['workspace_resources']
    assert ws_res['documents'][0]['id'] == 'doc-note'
    assert ws_res['datasets'][0]['usage_scope'] == 'smoke_only'
    assert ws_res['code_dir']['id'] == 'code-local'
    assert req.problems(contract) == []


def test_p7_seam_behavior_requirement_polarity_none_on_spark_profile(tmp_path):
    """I3: A verified contract with a behavior requirement (polarity: none) on a Spark target passes Planner intake."""
    # Create a disposable ontology copy with a Spark-profile target carrying a behavior requirement.
    onto_copy = tmp_path / 'onto'
    shutil.copytree(ONTO_DIR / 'ontology', onto_copy / 'ontology')
    shutil.copytree(ONTO_DIR / 'examples', onto_copy / 'examples')
    shutil.copytree(ONTO_DIR / 'tools', onto_copy / 'tools')
    shutil.copytree(ONTO_DIR / 'validation', onto_copy / 'validation')

    spark_beh_id = 'spec/qwen-flash-on-dgx-spark/behavior-target'
    qwen_target = load_yaml(ONTO_DIR / 'examples' / 'specs' / 'qwen-flash-on-pc.target.yaml')
    qwen_target['id'] = spark_beh_id
    qwen_target['given']['hardware'] = 'hw/dgx-spark'
    qwen_target['given']['environment'] = 'env/dgx-spark-measured-20261119'
    dump_yaml(onto_copy / 'examples' / 'specs' / 'qwen-flash-on-dgx-spark.behavior-target.yaml', qwen_target)

    work = tmp_path / 'spark-behavior'
    req_text = 'Add startup expert preloading into fast GPU cache while preserving c-equiv behavior.'
    g = run_cli(
        'ground',
        '--ontology', str(onto_copy),
        '--target', spark_beh_id,
        '--text', req_text,
        '--id', 'p7-spark-behavior',
        '--out-dir', str(work),
    )
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = make_qwen_behavior_decision('p7-spark-behavior', equiv_relation='holds', equiv_basis='absolute')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work), '--ontology', str(onto_copy), '--target', spark_beh_id)
    assert v.returncode == 0, f'verify failed:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['measurement']['observed']['c-equiv']['polarity'] == 'none'
    assert req.problems(contract) == []


def test_p7_seam_qwen_pc_target_behavior_requirement(tmp_path):
    """I3/I6: Ontology PC reference spec verifies cleanly in Compiler; Planner gates only the non-lab PC hardware profile."""
    work = tmp_path / 'qwen-pc-seam'
    req_text = 'Add startup expert preloading into fast GPU cache while preserving c-equiv behavior.'
    g = run_cli('ground', '--target', QWEN_TARGET, '--text', req_text, '--id', 'p7-qwen-pc', '--out-dir', str(work))
    assert g.returncode == 0, f'ground failed:\n{g.stdout}\n{g.stderr}'

    dec = make_qwen_behavior_decision('p7-qwen-pc', equiv_relation='holds', equiv_basis='absolute')
    dump_yaml(work / 'decision.yaml', dec)

    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, f'Intent Compiler failed on qwen-flash-on-pc:\n{v.stdout}\n{v.stderr}'
    assert '0 findings' in v.stdout

    contract = load_yaml(work / 'contract.yaml')
    assert contract['measurement']['observed']['c-equiv']['polarity'] == 'none'
    # qwen-flash-on-pc is an ontology PC reference spec (hw/pc-12g-64g), not a deployed Factory lab target
    # (jetson-orin / spark-gb10). Planner must accept the behavior/polarity schema and reject ONLY the PC profile.
    probs = req.problems(contract)
    assert len(probs) == 1, f'Expected only hardware-profile gate, got: {probs}'
    assert 'pc-12g-64g' in probs[0] and 'unsupported target hardware profile' in probs[0]
