"""Intent Compiler caching, telemetry, resilience, cancellation and request compatibility."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import types
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.factory import ai_planner, footage, intent_compiler as compiler
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

ONTO_ROOT = compiler.ontology_root()
EXAMPLES = ONTO_ROOT / 'compiler' / 'examples'
PRELOAD = EXAMPLES / 'muse-nvfp4-preload'
RUNS = '/api/factory/intent/runs'
ORIGIN = {'Origin': 'http://testserver'}


@pytest.fixture(autouse=True)
def _isolate_model_credentials(monkeypatch: pytest.MonkeyPatch):
    for role in ('AGENT', 'REVIEW'):
        monkeypatch.delenv(f'FACTORY_{role}_API_KEY', raising=False)
        monkeypatch.delenv(f'FACTORY_{role}_API_KEY_FILE', raising=False)


def _preload_request_text() -> str:
    return json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))['description']


def _preload_decision_text() -> str:
    return (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')


def _copy_ontology(dst: Path) -> Path:
    shutil.copytree(
        ONTO_ROOT,
        dst,
        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'),
    )
    return dst


def _make_client(
    root: Path,
    *,
    invoke=None,
    ontology_dir: Path | None = None,
) -> tuple[TestClient, FactoryIntentService]:
    svc = FactoryIntentService(
        root,
        ontology_dir=ontology_dir or ONTO_ROOT,
        invoke=invoke,
    )
    app = FastAPI()
    attach_intent_routes(app, svc)
    return TestClient(app), svc


def _install_fake_openjiuwen(monkeypatch: pytest.MonkeyPatch, model_cls: type) -> None:
    llm_mod = types.ModuleType('openjiuwen.core.foundation.llm')
    llm_mod.init_model = lambda *a, **kw: model_cls()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'openjiuwen', types.ModuleType('openjiuwen'))
    monkeypatch.setitem(sys.modules, 'openjiuwen.core', types.ModuleType('openjiuwen.core'))
    monkeypatch.setitem(sys.modules, 'openjiuwen.core.foundation', types.ModuleType('openjiuwen.core.foundation'))
    monkeypatch.setitem(sys.modules, 'openjiuwen.core.foundation.llm', llm_mod)


# ---------------------------------------------------------------------------
# 1. KV Prefix Cache optimization (A-09 content hash + A-10 build_prompt compat)
# ---------------------------------------------------------------------------


def test_kv_prefix_split_shrinks_user_prompt_and_preserves_instructions(tmp_path: Path):
    compiler.clear_system_prompt_cache()
    sys_prompt_1 = compiler.build_system_prompt(onto=ONTO_ROOT)
    sys_prompt_2 = compiler.build_system_prompt(onto=ONTO_ROOT)
    assert sys_prompt_1 is sys_prompt_2

    skill_text = (ONTO_ROOT / 'compiler' / 'SKILL.md').read_text(encoding='utf-8').strip()
    checks_text = (ONTO_ROOT / 'compiler' / 'references' / 'checks.yaml').read_text(encoding='utf-8').strip()
    schema_text = (ONTO_ROOT / 'compiler' / 'references' / 'decision.schema.json').read_text(encoding='utf-8').strip()

    assert compiler.SYSTEM.strip() in sys_prompt_1
    assert skill_text in sys_prompt_1
    assert checks_text in sys_prompt_1
    assert schema_text in sys_prompt_1

    ground_stub = 'request:\n  id: demo\n  description: Optimize preload\n'
    types_stub = 'types:\n  - id: expert-cache\n'

    # A-10: default build_prompt() keeps include_static_refs=True for 100% backward compat with external callers.
    default_user = compiler.build_prompt(ground_stub, types_stub, onto=ONTO_ROOT, past_context='parent_run=r1')
    assert '## Closed Vocabularies & Rules' in default_user
    assert '## Decision Schema' in default_user

    # KV-prefix lean prompt (used inside compile_intent) shrinks per-turn user message by >= 45 KB.
    lean_user = compiler.build_prompt(
        ground_stub,
        types_stub,
        onto=ONTO_ROOT,
        past_context='parent_run=r1',
        include_static_refs=False,
    )
    savings_bytes = len(default_user.encode('utf-8')) - len(lean_user.encode('utf-8'))
    assert savings_bytes >= 45_000, f'Expected >=45 KB user-prompt shrink, got {savings_bytes} bytes'
    assert '## Closed Vocabularies & Rules' not in lean_user
    assert '## Decision Schema' not in lean_user
    assert ground_stub.strip() in lean_user
    assert types_stub.strip() in lean_user
    assert 'parent_run=r1' in lean_user
    assert '## Resource Digest Schema' not in lean_user

    chunked_user = compiler.build_prompt(
        ground_stub, types_stub, onto=ONTO_ROOT, chunked_docs=True, include_static_refs=False,
    )
    assert '## Resource Digest Schema' in chunked_user

    # A-09 seeded negative control: equal-length overwrite with IDENTICAL mtime_ns invalidates cache!
    onto_copy = _copy_ontology(tmp_path / 'onto-kv')
    skill_path = onto_copy / 'compiler' / 'SKILL.md'
    orig_bytes = skill_path.read_bytes()
    orig_st = skill_path.stat()
    sp_before = compiler.build_system_prompt(onto=onto_copy)

    # Replace first 4 ASCII letters with equal-length marker, then restore exact original (atime_ns, mtime_ns)!
    patched_text = orig_bytes.decode('utf-8')
    idx = patched_text.find('Intent')
    assert idx >= 0
    equal_len_text = patched_text[:idx] + 'INTENT' + patched_text[idx + 6:]
    assert len(equal_len_text.encode('utf-8')) == len(orig_bytes)
    skill_path.write_text(equal_len_text, encoding='utf-8', newline='')
    os.utime(skill_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    sp_after = compiler.build_system_prompt(onto=onto_copy)
    assert sp_after != sp_before
    assert 'INTENT' in sp_after


def test_compile_intent_passes_static_refs_in_system_and_lean_user_prompt(tmp_path: Path):
    seen_calls: list[tuple[str, str]] = []

    async def invoke(prompt: str, system: str) -> dict[str, Any]:
        seen_calls.append((prompt, system))
        return {'text': _preload_decision_text()}

    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            tmp_path / 'run-kv',
            ontology_dir=ONTO_ROOT,
            invoke=invoke,
            rounds=1,
        )
    )
    assert status['state'] == 'succeeded', status
    assert len(seen_calls) == 1
    user_prompt, system_prompt = seen_calls[0]
    assert '## Closed Vocabularies & Rules (references/checks.yaml)' in system_prompt
    assert '## Decision Schema (references/decision.schema.json)' in system_prompt
    assert len(system_prompt.encode('utf-8')) >= 48_000
    assert '## Closed Vocabularies & Rules' not in user_prompt
    assert '## Decision Schema' not in user_prompt
    assert '## Grounding Packet (ground.yaml)' in user_prompt
    assert '## Verbatim Candidate Node Type Definitions' in user_prompt


# ---------------------------------------------------------------------------
# 2. Cold ontology reload elimination (A-09 content hash + A-07 inspect_node_types)
# ---------------------------------------------------------------------------


def test_doctor_cache_hits_and_invalidates_on_equal_length_same_mtime_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    compiler.clear_doctor_cache()
    onto_copy = _copy_ontology(tmp_path / 'onto-doc')
    real_run_cli = compiler._run_cli
    doctor_cli_calls: list[list[str]] = []

    def spy_run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120, **kw):
        if args and args[0] == 'doctor':
            doctor_cli_calls.append(list(args))
        return real_run_cli(args, onto=onto, timeout=timeout, **kw)

    monkeypatch.setattr(compiler, '_run_cli', spy_run_cli)

    first = compiler.doctor(ontology_dir=onto_copy)
    assert first['ready'] is True
    assert len(doctor_cli_calls) == 1

    # Mutating caller dict must not poison the cache.
    first['ready'] = False
    second = compiler.doctor(ontology_dir=onto_copy)
    assert second['ready'] is True
    assert len(doctor_cli_calls) == 1

    # use_cache=False bypasses cache.
    third = compiler.doctor(ontology_dir=onto_copy, use_cache=False)
    assert third['ready'] is True
    assert len(doctor_cli_calls) == 2

    # clear_doctor_cache() forces reload.
    compiler.clear_doctor_cache()
    fourth = compiler.doctor(ontology_dir=onto_copy)
    assert fourth['ready'] is True
    assert len(doctor_cli_calls) == 3

    # A-09 seeded negative control: equal-length overwrite with IDENTICAL mtime_ns invalidates doctor cache!
    target_file = onto_copy / 'examples' / 'specs' / 'muse-spark-open-on-dgx-spark.target.yaml'
    orig_text = target_file.read_text(encoding='utf-8')
    orig_st = target_file.stat()
    assert 'muse-spark-open' in orig_text
    # Equal-length comment tweak with restored identical mtime_ns
    mutated = orig_text.replace('target', 'TARGET', 1) if orig_text.startswith('#') else orig_text
    if mutated == orig_text:
        # Find a safe comment or summary word to swap case with identical byte length
        marker = 'DGX Spark'
        assert marker in orig_text
        mutated = orig_text.replace(marker, 'dgx spark', 1)
    assert len(mutated.encode('utf-8')) == len(orig_text.encode('utf-8'))
    target_file.write_text(mutated, encoding='utf-8', newline='')
    os.utime(target_file, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    fifth = compiler.doctor(ontology_dir=onto_copy)
    assert fifth['ready'] is True
    assert len(doctor_cli_calls) == 4, 'Equal-length same-mtime overwrite MUST invalidate doctor() cache'

    # Breaking node-types file invalidates cache and reports NOT READY.
    (onto_copy / 'ontology' / 'node-types.draft.yaml').unlink()
    broken = compiler.doctor(ontology_dir=onto_copy)
    assert broken['ready'] is False
    assert len(doctor_cli_calls) == 5


def test_inspect_node_types_batches_prevalidates_bisects_and_merges_single_doc(monkeypatch: pytest.MonkeyPatch):
    real_run_cli = compiler._run_cli
    type_calls: list[list[str]] = []

    def spy_run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120, **kw):
        if args and args[0] == 'type':
            type_calls.append(list(args))
        return real_run_cli(args, onto=onto, timeout=timeout, **kw)

    monkeypatch.setattr(compiler, '_run_cli', spy_run_cli)

    ids_12 = [
        'configuration', 'memory-planning', 'model-loading', 'telemetry',
        'expert-cache', 'residency-policy', 'expert-fetch', 'storage-reader',
        'expert-source', 'kv-cache', 'decode-loop', 'prefill-loop',
    ]
    out = compiler.inspect_node_types(ids_12, onto=ONTO_ROOT)
    assert len(type_calls) == 1, f'Expected 1 batched subprocess call for 12 IDs, got {len(type_calls)}'
    parsed = yaml.safe_load(out)
    assert isinstance(parsed, dict)
    found_ids = {entry['id'] for entry in parsed.get('types', [])}
    assert 'expert-cache' in found_ids and 'residency-policy' in found_ids

    # A-07 negative control 1: option-like flags (-h, --bad-flag, --ontology) are rejected BEFORE CLI,
    # valid IDs survive in a single YAML doc, and invalid + unknown IDs are reported in `missing`!
    type_calls.clear()
    mixed_out = compiler.inspect_node_types(
        ['expert-cache', '--bad-flag', '-h', '--ontology', 'no-such-type-xyz'],
        onto=ONTO_ROOT,
    )
    assert len(type_calls) == 1
    assert '--bad-flag' not in type_calls[0] and '-h' not in type_calls[0]
    mixed_doc = yaml.safe_load(mixed_out)
    assert isinstance(mixed_doc, dict)
    assert [t['id'] for t in mixed_doc['types']] == ['expert-cache']
    assert {'--bad-flag', '-h', '--ontology', 'no-such-type-xyz'}.issubset(set(mixed_doc['missing']))

    # A-07 negative control 2: when a batch CLI call fails on one poisoned ID, bisect isolates it so valid IDs survive!
    def poisoned_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120, **kw):
        if 'poison-type' in args:
            return subprocess.CompletedProcess(args, 2, stdout='', stderr='boom on poison-type')
        return real_run_cli(args, onto=onto, timeout=timeout, **kw)

    monkeypatch.setattr(compiler, '_run_cli', poisoned_cli)
    bisected_out = compiler.inspect_node_types(
        ['expert-cache', 'poison-type', 'residency-policy', 'telemetry'],
        onto=ONTO_ROOT,
    )
    bisected_doc = yaml.safe_load(bisected_out)
    assert isinstance(bisected_doc, dict)
    assert {t['id'] for t in bisected_doc['types']} == {'expert-cache', 'residency-policy', 'telemetry'}
    assert 'poison-type' in bisected_doc['missing']

    # Safe arg ceiling (> 64 IDs splits into batches of 64 + 6 and merges into ONE single YAML doc).
    batch_sizes: list[int] = []

    def stub_run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120, **kw):
        id_slice = args[1:args.index('--ontology')]
        batch_sizes.append(len(id_slice))
        doc = {'effect_levels': ['read'], 'missing': [], 'types': [{'id': tid} for tid in id_slice]}
        return subprocess.CompletedProcess(args, 0, stdout=yaml.safe_dump(doc, sort_keys=False), stderr='')

    monkeypatch.setattr(compiler, '_run_cli', stub_run_cli)
    ids_70 = [f'type-{i}' for i in range(70)]
    out_70 = compiler.inspect_node_types(ids_70, onto=ONTO_ROOT)
    assert batch_sizes == [64, 6]
    merged_70 = yaml.safe_load(out_70)
    assert isinstance(merged_70, dict)
    assert len(merged_70['types']) == 70
    assert merged_70['effect_levels'] == ['read']


# ---------------------------------------------------------------------------
# 3. Telemetry observability + A-05 file-backed API key redaction
# ---------------------------------------------------------------------------


def test_telemetry_persisted_across_rounds_turns_and_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    run_dir = tmp_path / 'run-telemetry'
    secret_token = 'sk-' + 'TestTelemetryRedaction' + '9876543210'
    # A-05: also test an opaque file-backed API key (NO sk- prefix!) loaded via FACTORY_AGENT_API_KEY_FILE.
    opaque_file_key = 'opaque_file_backed_key_' + '9f8e7d6c5b4a3210'
    key_file = tmp_path / 'api_key.txt'
    key_file.write_text(opaque_file_key + '\n', encoding='utf-8')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY_FILE', str(key_file))

    replies = iter([
        {
            'text': 'inspect_types: [expert-cache]',
            'identity': {
                'requested': 'gpt-5-req',
                'effective': f'gpt-5.4-{opaque_file_key}',
                'basis': f'api key {secret_token} / {opaque_file_key} at {tmp_path}',
            },
            'usage': {
                'input_tokens': 1200,
                'output_tokens': 80,
                'cached_tokens': 900,
                'cost_usd': 0.0012,
            },
        },
        {
            'text': 'not valid yaml: [',
            'effective_model': 'gpt-5.4-effective',
            'tokens': {'prompt_tokens': 1300, 'completion_tokens': 40},
            'cost_usd': 0.0008,
        },
        {
            'text': _preload_decision_text(),
            'identity': {'requested': 'gpt-5-req', 'effective': 'gpt-5.4-effective', 'basis': 'codex'},
            'usage': {
                'input_tokens': 1500,
                'output_tokens': 400,
                'prompt_tokens_details': {'cached_tokens': 1100},
                'cost_amount': 0.0025,
                'currency': 'USD',
            },
        },
    ])

    async def invoke(prompt: str, system: str) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return next(replies)

    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=invoke,
            rounds=2,
        )
    )
    assert status['state'] == 'succeeded', status

    status_doc = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
    record_doc = json.loads((run_dir / 'intent-record.json').read_text(encoding='utf-8'))
    r1_doc = json.loads((run_dir / 'rounds' / '1' / 'result.json').read_text(encoding='utf-8'))
    r2_doc = json.loads((run_dir / 'rounds' / '2' / 'result.json').read_text(encoding='utf-8'))

    for doc in (status_doc, record_doc):
        tel = doc['telemetry']
        assert tel['model_calls'] == 3
        assert tel['retries'] == 0
        assert tel['total_duration_s'] > 0
        assert tel['model_duration_s'] > 0
        assert tel['model'] == 'gpt-5.4-effective'
        assert tel['usage']['input_tokens'] == 4000
        assert tel['usage']['output_tokens'] == 520
        assert tel['usage']['total_tokens'] == 4520
        assert tel['usage']['cached_tokens'] == 2000
        assert tel['usage']['cost_usd'] == pytest.approx(0.0045)

    assert r1_doc['duration_s'] > 0 and r1_doc['model_calls'] == 2
    assert r1_doc['usage']['input_tokens'] == 2500
    assert r2_doc['duration_s'] > 0 and r2_doc['model_calls'] == 1
    assert r2_doc['usage']['input_tokens'] == 1500
    assert r2_doc['model'] == 'gpt-5.4-effective'

    # Zero sk- secrets, zero opaque file-backed API keys, and zero host paths in ALL persisted artifacts!
    for artifact in (
        run_dir / 'status.json',
        run_dir / 'intent-record.json',
        run_dir / 'rounds' / '1' / 'result.json',
        run_dir / 'rounds' / '2' / 'result.json',
    ):
        raw = artifact.read_text(encoding='utf-8')
        assert secret_token not in raw
        assert opaque_file_key not in raw
        assert str(tmp_path).replace('\\', '/') not in raw.replace('\\\\', '/').replace('\\', '/')


def test_redaction_reads_only_factory_model_key_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reads = []
    values = {}
    for role in ('AGENT', 'REVIEW'):
        file = tmp_path / role.lower()
        values[file] = f'opaque-{role}-fixture'
        file.write_text(values[file], encoding='utf-8')
        monkeypatch.setenv(f'FACTORY_{role}_API_KEY_FILE', str(file))
    unrelated = tmp_path / 'unrelated'
    unrelated.write_text('unrelated service', encoding='utf-8')
    for prefix in ('UNRELATED', 'OTHER_SERVICE', 'FACTORY_UNRELATED'):
        for suffix in ('API_KEY_FILE', 'KEY_FILE', 'TOKEN_FILE', 'SECRET_FILE'):
            monkeypatch.setenv(f'{prefix}_{suffix}', str(unrelated))

    read_text = Path.read_text

    def observe(file, *args, **kwargs):
        reads.append(file)
        return read_text(file, *args, **kwargs)

    scrub = compiler.make_scrubber()
    monkeypatch.setattr(Path, 'read_text', observe)
    result = scrub({'metadata': list(values.values()), 'status': 'unrelated service'})
    assert result == {'metadata': ['<redacted>', '<redacted>'], 'status': 'unrelated service'}
    assert set(reads) == set(values)


def test_ai_planner_replan_invoke_redacts_file_backed_key_across_identity_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-05 seeded negative control: file-backed API key echoed in response_model/usage is scrubbed by ai_planner."""
    opaque_key = 'opaque_adapter_secret_' + '1122334455667788'
    key_file = tmp_path / 'planner_key.txt'
    key_file.write_text(opaque_key, encoding='utf-8')
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.example.invalid/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', f'model-{opaque_key}')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY_FILE', str(key_file))

    class _FakeUsage:
        def model_dump(self, mode='json'):
            return {'input_tokens': 10, 'output_tokens': 5, 'debug_note': f'auth={opaque_key}'}

    class _FakeResponse:
        tool_calls = None
        content = f'ok {opaque_key}'
        response_model = f'effective-{opaque_key}'
        usage_metadata = _FakeUsage()

    class _FakeModel:
        async def invoke(self, messages):
            return _FakeResponse()

    _install_fake_openjiuwen(monkeypatch, _FakeModel)
    out = asyncio.run(ai_planner._jiuwen_replan_invoke('prompt', 'system', caller_label='Intent Compiler'))
    serialized = json.dumps(out)
    assert opaque_key not in serialized
    assert '<redacted>' in out['text']
    assert '<redacted>' in out['identity']['effective']
    assert '<redacted>' in out['identity']['requested']
    assert '<redacted>' in out['usage']['debug_note']


# ---------------------------------------------------------------------------
# 4. Resilience: caller_label, A-06 retry filter, A-08 telemetry/inner timeout
# ---------------------------------------------------------------------------


class _FakeHttpStatusError(Exception):
    def __init__(self, status_code: int, message: str = ''):
        super().__init__(message or f'HTTP {status_code}')
        self.status_code = status_code


def test_all_http_client_errors_override_transient_hints():
    for status in range(400, 500):
        typed = _FakeHttpStatusError(status, 'Gateway Timeout')
        typed.retryable = True
        wrapped = RuntimeError(f'HTTP {status}: Service Unavailable')
        response = RuntimeError('upstream connection reset')
        response.response = types.SimpleNamespace(status_code=status)
        for error in (typed, wrapped, response):
            assert ai_planner._classify_api_error(error) == (type(error).__name__, status, False)
            assert not compiler._is_transient_invoke_error(error)


def test_caller_label_attributes_intent_compiler_vs_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.example.invalid/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'test-model')

    class _FakeFailingModel:
        async def invoke(self, messages):
            raise RuntimeError('upstream refused')

    class _FakeToolCallResponse:
        tool_calls = [{'name': 'shell'}]
        content = ''
        response_model = 'test-model'
        usage_metadata = None

    class _FakeToolCallModel:
        async def invoke(self, messages):
            return _FakeToolCallResponse()

    _install_fake_openjiuwen(monkeypatch, _FakeFailingModel)

    # Identity compatibility preserved for existing callers/tests.
    assert compiler.default_model_invoke() is ai_planner._jiuwen_replan_invoke

    # Default caller_label keeps Scheduler backward compat.
    with pytest.raises(RuntimeError, match='Scheduler model API failed: RuntimeError'):
        asyncio.run(ai_planner._jiuwen_replan_invoke('prompt', 'system'))

    # Direct caller_label='Intent Compiler' and compile_intent() (both invoke=None and invoke=default_model_invoke())
    # attribute Stage-1 errors to 'Intent Compiler' and never 'Scheduler model API failed'.
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(ai_planner._jiuwen_replan_invoke('prompt', 'system', caller_label='Intent Compiler'))
    msg = str(exc_info.value)
    assert 'Intent Compiler model API failed:' in msg
    assert 'Scheduler model API failed' not in msg

    for label, inv in (('default_none', None), ('explicit_default', compiler.default_model_invoke())):
        status = asyncio.run(
            compiler.compile_intent(
                _preload_request_text(),
                tmp_path / f'run-label-{label}',
                ontology_dir=ONTO_ROOT,
                invoke=inv,
                rounds=1,
                max_transient_retries=0,
            )
        )
        assert status['state'] == 'failed'
        assert 'Intent Compiler model API failed:' in (status.get('error') or '')
        assert 'Scheduler model API failed' not in (status.get('error') or '')

    # Tool-call rejection message also respects caller_label.
    _install_fake_openjiuwen(monkeypatch, _FakeToolCallModel)
    with pytest.raises(ValueError, match='The scheduler replanner requires a text response'):
        asyncio.run(ai_planner._jiuwen_replan_invoke('prompt', 'system'))
    with pytest.raises(ValueError, match='Intent Compiler requires a text response'):
        asyncio.run(ai_planner._jiuwen_replan_invoke('prompt', 'system', caller_label='Intent Compiler'))


@pytest.mark.parametrize(
    'wrapped_exc',
    [
        ValueError('TimeoutError: 503 Service Unavailable rate limit'),
        _FakeHttpStatusError(401, 'Unauthorized: rate limit token invalid'),
        _FakeHttpStatusError(400, 'Bad Request: gateway timeout field invalid'),
        _FakeHttpStatusError(429, 'Too Many Requests'),
    ],
    ids=['value_error_with_transient_words', 'http_401_with_rate_limit', 'http_400_with_gateway_timeout', 'http_429'],
)
def test_wrapped_replan_invoke_preserves_non_retryable_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapped_exc: Exception,
):
    """A-06 seeded negative control: RuntimeError from None wrapper NEVER retries ValueError or 401/4xx."""
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.example.invalid/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'test-model')
    calls = 0

    class _FakeWrappedErrModel:
        async def invoke(self, messages):
            nonlocal calls
            calls += 1
            raise wrapped_exc

    _install_fake_openjiuwen(monkeypatch, _FakeWrappedErrModel)
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            tmp_path / 'run-a06-noretry',
            ontology_dir=ONTO_ROOT,
            invoke=compiler.default_model_invoke(),
            rounds=1,
            max_transient_retries=2,
            retry_backoff_s=0.005,
        )
    )
    assert status['state'] == 'failed'
    assert calls == 1, f'Wrapped {wrapped_exc!r} must NEVER be retried (calls={calls})'
    assert status['telemetry']['retries'] == 0
    assert status['telemetry']['model_calls'] == 1


def test_wrapped_replan_invoke_retries_transient_503_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-06 positive control: wrapped HTTP 503 carries retryable=True and recovers."""
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.example.invalid/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'test-model')
    calls = 0

    class _FakeResp:
        tool_calls = None
        content = _preload_decision_text()
        response_model = 'recovered-503'
        usage_metadata = None

    class _FakeFlakyModel:
        async def invoke(self, messages):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise _FakeHttpStatusError(503, 'Service Unavailable')
            return _FakeResp()

    _install_fake_openjiuwen(monkeypatch, _FakeFlakyModel)
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            tmp_path / 'run-a06-retry503',
            ontology_dir=ONTO_ROOT,
            invoke=compiler.default_model_invoke(),
            rounds=1,
            max_transient_retries=2,
            retry_backoff_s=0.005,
        )
    )
    assert status['state'] == 'succeeded', status
    assert calls == 3
    assert status['telemetry']['retries'] == 2
    assert status['telemetry']['model_calls'] == 3


@pytest.mark.parametrize(
    'transient_exc',
    [
        TimeoutError('gateway timed out'),
        ConnectionResetError('peer reset connection'),
        _FakeHttpStatusError(502, 'Bad Gateway'),
        _FakeHttpStatusError(503, 'Service Unavailable'),
        _FakeHttpStatusError(504, 'Gateway Timeout'),
        RuntimeError('Intent Compiler model API failed: APIStatusError: Error code: 503 - Service Unavailable'),
    ],
    ids=['timeout', 'conn_reset', 'http_502', 'http_503', 'http_504', 'wrapped_runtime_503'],
)
def test_transient_errors_retried_bounded_and_recover(tmp_path: Path, transient_exc: Exception):
    calls = 0

    async def flaky_invoke(prompt: str, system: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise transient_exc
        return {'text': _preload_decision_text(), 'model': 'recovered-model'}

    run_dir = tmp_path / 'run-retry-ok'
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=flaky_invoke,
            rounds=1,
            max_transient_retries=2,
            retry_backoff_s=0.005,
        )
    )
    assert status['state'] == 'succeeded', status
    assert calls == 3
    assert status['telemetry']['retries'] == 2
    assert status['telemetry']['model_calls'] == 3
    events = [ev['event'] for ev in footage.read_footage(run_dir)]
    assert events.count('intent.model_retry') == 2


def test_transient_retry_exhaustion_is_bounded(tmp_path: Path):
    calls = 0

    async def always_503(prompt: str, system: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise _FakeHttpStatusError(503, 'Service Unavailable')

    run_dir = tmp_path / 'run-retry-exhaust'
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=always_503,
            rounds=1,
            max_transient_retries=2,
            retry_backoff_s=0.005,
        )
    )
    assert status['state'] == 'failed'
    assert calls == 3  # 1 initial + 2 retries
    assert status['telemetry']['retries'] == 2
    assert status['telemetry']['model_calls'] == 3


@pytest.mark.parametrize(
    'non_transient_kind',
    ['malformed_reply', 'value_error', 'http_400', 'http_401', 'plain_runtime_error'],
)
def test_deterministic_errors_are_never_retried(tmp_path: Path, non_transient_kind: str):
    """Seeded negative control: non-transient / deterministic errors must NEVER be retried."""
    calls = 0

    async def bad_invoke(prompt: str, system: str) -> Any:
        nonlocal calls
        calls += 1
        if non_transient_kind == 'malformed_reply':
            return {'content': 'missing text key'}  # triggers ModelReplyError
        if non_transient_kind == 'value_error':
            raise ValueError('HTTP 429 invalid parameter')
        if non_transient_kind == 'http_400':
            raise _FakeHttpStatusError(400, 'Bad Request')
        if non_transient_kind == 'http_401':
            raise _FakeHttpStatusError(401, 'Unauthorized')
        raise RuntimeError('Intent Compiler model API failed: invalid request schema')

    run_dir = tmp_path / f'run-noretry-{non_transient_kind}'
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=bad_invoke,
            rounds=1,
            max_transient_retries=2,
            retry_backoff_s=0.005,
        )
    )
    assert status['state'] == 'failed'
    assert calls == 1, f'{non_transient_kind} should NOT have been retried (calls={calls})'
    assert status['telemetry']['retries'] == 0
    assert status['telemetry']['model_calls'] == 1


def test_compile_timeout_s_enforces_overall_deadline_and_records_inflight_call_telemetry(tmp_path: Path):
    """A-08: overall compile_timeout_s records model_calls==1 and model_duration_s>0 for interrupted call."""
    with pytest.raises(ValueError, match='compile_timeout_s'):
        asyncio.run(compiler.compile_intent('x', tmp_path / 'bad-t', compile_timeout_s=0))
    with pytest.raises(ValueError, match='compile_timeout_s'):
        asyncio.run(compiler.compile_intent('x', tmp_path / 'bad-bool', compile_timeout_s=True))  # type: ignore[arg-type]

    async def slow_invoke(prompt: str, system: str) -> dict[str, Any]:
        await asyncio.sleep(10.0)
        return {'text': _preload_decision_text()}

    run_dir = tmp_path / 'run-deadline'
    compiler.doctor(ontology_dir=ONTO_ROOT)
    t0 = time.monotonic()
    status = asyncio.run(
        compiler.compile_intent(
            _preload_request_text(),
            run_dir,
            ontology_dir=ONTO_ROOT,
            invoke=slow_invoke,
            rounds=1,
            compile_timeout_s=2.0,
        )
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 8.0
    assert status['state'] == 'failed'
    assert 'timed out' in (status.get('error') or '').lower()
    status_disk = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
    assert status_disk['state'] == 'failed'
    assert status_disk['telemetry']['model_calls'] == 1
    assert status_disk['telemetry']['model_duration_s'] > 0
    events = [ev['event'] for ev in footage.read_footage(run_dir)]
    assert 'intent.failed' in events


@pytest.mark.parametrize('compile_timeout_s', [None, 30.0], ids=['no_deadline', 'unexpired_deadline'])
def test_non_deadline_timeout_error_persists_terminal_failed_and_reraises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    compile_timeout_s: float | None,
):
    """A-08 + #36 regression: uncaught inner TimeoutError persists terminal failed status AND re-raises cleanly."""
    real_run_cli = compiler._run_cli
    compiler.doctor(ontology_dir=ONTO_ROOT)

    def fail_ground_timeout(args: list[str], *, onto: Path | None = None, timeout: int = 120, **kw):
        if args and args[0] == 'ground':
            raise TimeoutError('ground subprocess timed out')
        return real_run_cli(args, onto=onto, timeout=timeout, **kw)

    monkeypatch.setattr(compiler, '_run_cli', fail_ground_timeout)
    run_dir = tmp_path / f'run-inner-to-{compile_timeout_s}'
    with pytest.raises(TimeoutError, match='ground subprocess timed out'):
        asyncio.run(
            compiler.compile_intent(
                'Optimize Granite-4.0-H-Tiny on Bluezone',
                run_dir,
                ontology_dir=ONTO_ROOT,
                compile_timeout_s=compile_timeout_s,
            )
        )
    # Must NOT remain stuck in 'running' on disk!
    status_disk = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
    assert status_disk['state'] == 'failed'
    assert 'ground subprocess timed out' in (status_disk.get('error') or '')
    assert 'telemetry' in status_disk


def test_compile_intent_cancelled_error_persists_state_telemetry_emits_event_and_reraises(tmp_path: Path):
    """A-08: cancelled in-flight model call accounts model_calls==1 and model_duration_s>0 in finally."""
    run_dir = tmp_path / 'run-cancel-direct'
    entered = asyncio.Event()
    invoke_calls = 0

    async def blocking_invoke(prompt: str, system: str) -> dict[str, Any]:
        nonlocal invoke_calls
        invoke_calls += 1
        entered.set()
        await asyncio.sleep(30.0)
        return {'text': _preload_decision_text()}

    async def driver():
        task = asyncio.create_task(
            compiler.compile_intent(
                _preload_request_text(),
                run_dir,
                ontology_dir=ONTO_ROOT,
                invoke=blocking_invoke,
                rounds=1,
                max_transient_retries=2,
                retry_backoff_s=0.005,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=30.0)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(driver())
    assert invoke_calls == 1  # CancelledError is NEVER retried
    status_disk = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
    record_disk = json.loads((run_dir / 'intent-record.json').read_text(encoding='utf-8'))
    assert status_disk['state'] == 'cancelled'
    assert status_disk['phase'] is None
    assert status_disk['telemetry']['model_calls'] == 1
    assert status_disk['telemetry']['model_duration_s'] > 0
    assert record_disk['outcome'] == 'cancelled'
    assert record_disk['telemetry']['model_calls'] == 1
    events = [ev['event'] for ev in footage.read_footage(run_dir)]
    assert 'intent.cancelled' in events


# ---------------------------------------------------------------------------
# 5. HTTP Cancel Endpoint + A-02 & A-03 Deterministic Barrier Concurrency Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('nested', [False, True], ids=['top-level', 'resources'])
def test_legacy_request_metadata_does_not_trigger_local_reads_or_pack_checks(tmp_path: Path, nested: bool):
    request = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))
    request['target_profile'] = 'operator-legacy'
    metadata = {
        'documents': [{'id': 'note', 'role': 'reference', 'path': 'missing-note.md'}],
        'datasets': [{'id': 'data', 'role': 'speed_prompts', 'path': 'missing-prompts.txt'}],
        'code_dir': {'id': 'src', 'role': 'local_project', 'path': 'missing-project'},
    }
    request.update({'resources': metadata} if nested else metadata)

    async def invoke(prompt, system):
        return {'text': _preload_decision_text()}

    async def compile_request():
        service = FactoryIntentService(tmp_path, ontology_dir=ONTO_ROOT, invoke=invoke)
        result = await service.start_async({'input_json': request})
        run_id = result['id']
        await service.active[run_id]
        return service.detail(run_id)

    detail = asyncio.run(compile_request())
    assert detail['status']['state'] == 'succeeded', detail['status']
    assert detail['status']['telemetry']['model_calls'] == 1


def test_http_cancel_in_flight_run_frees_lock_and_validates_states(tmp_path: Path):
    entered = threading.Event()
    mode = {'block': True}

    async def controllable_invoke(prompt: str, system: str) -> dict[str, Any]:
        if mode['block']:
            entered.set()
            await asyncio.sleep(30.0)
        return {'text': _preload_decision_text(), 'model': 'cancel-test-model'}

    client, svc = _make_client(tmp_path / 'http-cancel', invoke=controllable_invoke)
    with client:
        # Unknown run ID -> 404 (valid format and malformed format).
        assert client.post(f'{RUNS}/intent-20260101T000000Z-deadbe/cancel', headers=ORIGIN).status_code == 404
        assert client.post(f'{RUNS}/not-a-valid-id/cancel', headers=ORIGIN).status_code == 404

        # Start first (blocking) run -> 202.
        r1 = client.post(RUNS, json={'text': _preload_request_text()}, headers=ORIGIN)
        assert r1.status_code == 202, r1.text
        run1_id = r1.json()['id']
        assert entered.wait(timeout=30.0), 'blocking invoke was never entered'

        # While active, a second run is rejected with HTTP 409.
        assert client.post(RUNS, json={'text': _preload_request_text()}, headers=ORIGIN).status_code == 409

        # Cancel with cross-site Origin header -> 403 (same-origin guard enforced).
        assert client.post(
            f'{RUNS}/{run1_id}/cancel', headers={'Origin': 'https://evil.example'},
        ).status_code == 403

        # Cancel with Origin -> 200, state='cancelled', lock freed!
        r_cancel = client.post(f'{RUNS}/{run1_id}/cancel', headers=ORIGIN)
        assert r_cancel.status_code == 200, r_cancel.text
        body = r_cancel.json()
        assert body['id'] == run1_id
        assert body['state'] == 'cancelled'
        assert body['status']['state'] == 'cancelled'
        assert svc.active == {}

        detail1 = client.get(f'{RUNS}/{run1_id}').json()
        assert detail1['status']['state'] == 'cancelled'
        assert client.get(RUNS).json()['busy'] == []

        # Cancelling an already-cancelled run returns 409.
        assert client.post(f'{RUNS}/{run1_id}/cancel', headers=ORIGIN).status_code == 409

        # Lock is freed -> next run immediately succeeds (no 409)!
        mode['block'] = False
        r2 = client.post(RUNS, json={'text': _preload_request_text()}, headers=ORIGIN)
        assert r2.status_code == 202, r2.text
        run2_id = r2.json()['id']
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            d2 = client.get(f'{RUNS}/{run2_id}').json()
            if d2['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(0.1)
        assert d2['status']['state'] == 'succeeded', d2['status']
        assert d2['status']['telemetry']['model'] == 'cancel-test-model'
        assert d2['rounds'][0]['duration_s'] >= 0

        # Cancelling an already-succeeded run returns 409 and preserves state='succeeded'.
        assert client.post(f'{RUNS}/{run2_id}/cancel', headers=ORIGIN).status_code == 409
        assert client.get(f'{RUNS}/{run2_id}').json()['status']['state'] == 'succeeded'


def test_a02_prep_cancel_race_never_launches_after_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A-02 deterministic thread-barrier test: cancelling during prep prevents commit_prep and _launch_compile."""
    entered = threading.Event()
    release = threading.Event()
    prep_exited = threading.Event()
    launched_ids: list[str] = []

    svc = FactoryIntentService(tmp_path / 'a02-prep-race', ontology_dir=ONTO_ROOT)
    svc._cancel_drain_timeout_s = 0.2
    orig_prepare = svc._prepare_start
    orig_launch = svc._launch_compile

    def gated_prepare(payload, directory, cancelled, commit_prep):
        try:
            entered.set()
            release.wait(timeout=5.0)
            return orig_prepare(payload, directory, cancelled, commit_prep)
        finally:
            prep_exited.set()

    def tracked_launch(intent_id, *args, **kwargs):
        launched_ids.append(intent_id)
        return orig_launch(intent_id, *args, **kwargs)

    monkeypatch.setattr(svc, '_prepare_start', gated_prepare)
    monkeypatch.setattr(svc, '_launch_compile', tracked_launch)

    async def scenario():
        start_task = asyncio.create_task(svc.start_async({'text': _preload_request_text()}))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        assert len(svc.active) == 1
        reserved_id = next(iter(svc.active))
        entry = svc._entries[reserved_id]

        # Cancel while prep is paused at barrier.
        cancel_res = await svc.cancel_async(reserved_id)
        assert cancel_res['state'] == 'cancelled'
        # While prep thread is still blocked at barrier, slot remains held (A-R2-03).
        assert reserved_id in svc.active
        assert not entry.cleanup_done.is_set()

        # Release prep barrier; cancelled prep must NOT commit or launch, and deferred cleanup releases the slot.
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await start_task
        await asyncio.wait_for(entry.cleanup_done.wait(), timeout=5.0)
        assert prep_exited.wait(timeout=5.0)
        assert launched_ids == []
        assert svc.active == {}
        assert not (svc.root / reserved_id).exists()

    asyncio.run(scenario())


def test_a03_to_thread_worker_never_overwrites_cancelled_and_holds_slot_until_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-03 deterministic thread-barrier test: late to_thread preset/verify worker cannot clobber cancelled -> failed."""
    entered = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()

    def slow_failing_preset(preset_id, directory, *, ontology_dir=None, roots=(), cancel_event=None):
        run = compiler.IntentRun(directory, roots=roots, ontology_dir=ontology_dir, cancel_event=cancel_event)
        run.update(state='running', phase='verify', started=time.time())
        entered.set()
        release.wait(timeout=5.0)
        try:
            # Late thread tries BOTH direct status fail update AND raising an uncaught exception!
            run.fail('late verify boom after cancel', phase='verify', task_id=preset_id)
            raise RuntimeError('late uncaught preset exception')
        finally:
            worker_done.set()

    monkeypatch.setattr(compiler, 'materialize_preset', slow_failing_preset)

    async def scenario():
        svc = FactoryIntentService(tmp_path / 'a03-drain', ontology_dir=ONTO_ROOT)
        svc._cancel_drain_timeout_s = 0.15
        started = await svc.start_async({'preset_id': 'muse-nvfp4-preload'})
        run_id = started['id']
        while not entered.is_set():
            await asyncio.sleep(0.01)

        # Cancel while worker thread is blocked at barrier.
        cancel_res = await svc.cancel_async(run_id)
        assert cancel_res['state'] == 'cancelled'
        # Active slot MUST remain held until the background worker thread actually finishes!
        assert run_id in svc.active

        # Release barrier so the late worker attempts run.fail(...) and raises RuntimeError.
        release.set()
        assert worker_done.wait(timeout=5.0)
        # Wait for event loop cleanup to drain.
        deadline = time.monotonic() + 5.0
        while svc.active and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert svc.active == {}

        # Monotonic terminal-state guard: status.json MUST remain 'cancelled', NEVER 'failed'!
        final_status = json.loads((svc.root / run_id / 'status.json').read_text(encoding='utf-8'))
        assert final_status['state'] == 'cancelled', final_status

    asyncio.run(scenario())


def test_r2_01_immediate_cancel_before_first_step_releases_slot_and_repeat_cancel_no_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R2-01: Cancelling a run task before its first coroutine step releases the slot; repeat cancel never deadlocks."""
    from fastapi import HTTPException

    entered = False

    async def fake_compile_intent(*args, **kwargs):
        nonlocal entered
        entered = True
        await asyncio.sleep(10)
        return {'state': 'succeeded'}

    monkeypatch.setattr(compiler, 'compile_intent', fake_compile_intent)
    svc = FactoryIntentService(tmp_path / 'r2-01', ontology_dir=ONTO_ROOT)

    async def scenario():
        # 1. Custom compile: immediate cancel before _runner() takes its first step.
        resp1 = await svc.start_async({'text': 'cancel immediately before first step'})
        rid1 = resp1['id']
        entry1 = svc._entries[rid1]
        task1 = svc.active[rid1]
        assert isinstance(task1, asyncio.Task)
        # Cancel directly without yielding so _runner()'s try/finally never executes!
        task1.cancel()
        await asyncio.wait_for(entry1.cleanup_done.wait(), timeout=2.0)
        assert not entered
        assert task1.done() and task1.cancelled()
        assert svc.active == {}
        assert rid1 not in svc._entries
        st1 = json.loads((svc.root / rid1 / 'status.json').read_text(encoding='utf-8'))
        assert st1['state'] == 'cancelled'

        # Repeat cancel MUST return 409 immediately without deadlocking!
        with pytest.raises(HTTPException) as exc1:
            await asyncio.wait_for(svc.cancel_async(rid1), timeout=2.0)
        assert exc1.value.status_code == 409

        # 2. Repeat cancel via cancel_async immediately after start_async (before first step) ALSO works & never deadlocks!
        resp2 = await svc.start_async({'text': 'second run after immediate cancel'})
        rid2 = resp2['id']
        cancel_res = await asyncio.wait_for(svc.cancel_async(rid2), timeout=2.0)
        assert cancel_res['state'] == 'cancelled'
        assert svc.active == {}

        # Calling cancel_async again on the already-cancelled run returns 409 without deadlocking!
        with pytest.raises(HTTPException) as exc2:
            await asyncio.wait_for(svc.cancel_async(rid2), timeout=2.0)
        assert exc2.value.status_code == 409

        # 3. Preset run: immediate pre-first-step cancel also cleans up cleanly!
        resp3 = await svc.start_async({'preset_id': 'muse-nvfp4-preload'})
        rid3 = resp3['id']
        entry3 = svc._entries[rid3]
        task3 = svc.active[rid3]
        task3.cancel()
        await asyncio.wait_for(entry3.cleanup_done.wait(), timeout=2.0)
        assert svc.active == {}
        # Verify slot is genuinely free for another start!
        resp4 = await svc.start_async({'text': 'run 4 succeeds cleanly'})
        rid4 = resp4['id']
        await asyncio.wait_for(svc.cancel_async(rid4), timeout=2.0)
        assert svc.active == {}

    asyncio.run(scenario())


def test_r2_02_queued_executor_future_cancelled_before_running_never_leaks_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R2-02: Cancelling a queued executor future before it starts (or submission failure) never leaks pending/busy."""
    svc = FactoryIntentService(tmp_path / 'r2-02', ontology_dir=ONTO_ROOT)
    svc._cancel_drain_timeout_s = 1.0

    async def scenario():
        loop = asyncio.get_running_loop()
        single_pool = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(single_pool)
        blocker_started = threading.Event()
        blocker_release = threading.Event()
        prep_ran = threading.Event()

        def occupy_worker():
            blocker_started.set()
            blocker_release.wait(timeout=5.0)

        orig_prepare = svc._prepare_start

        def spy_prepare(*args, **kwargs):
            prep_ran.set()
            return orig_prepare(*args, **kwargs)

        monkeypatch.setattr(svc, '_prepare_start', spy_prepare)

        try:
            # Occupy the sole executor worker thread so start_async's prepare job is strictly QUEUED.
            occupier = loop.run_in_executor(None, occupy_worker)
            while not blocker_started.is_set():
                await asyncio.sleep(0.005)

            start_task = asyncio.create_task(svc.start_async({'text': 'queued prep job'}))
            while not svc.active:
                await asyncio.sleep(0.005)
            queued_id = next(iter(svc.active))
            entry = svc._entries[queued_id]
            # Wait briefly so run_in_executor has submitted the queued future while blocker still holds the pool.
            for _ in range(20):
                if entry.pending_workers():
                    break
                await asyncio.sleep(0.005)
            assert len(entry.pending_workers()) == 1

            # Cancel BEFORE the queued job ever starts executing!
            cancel_res = await asyncio.wait_for(svc.cancel_async(queued_id), timeout=2.0)
            assert cancel_res['state'] == 'cancelled'
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(start_task, timeout=2.0)

            # Even while the sole worker thread is STILL blocked by occupier, queued future MUST be cleaned up!
            assert entry.pending_workers() == []
            assert entry.cleanup_done.is_set()
            assert svc.active == {}
            assert not prep_ran.is_set()
        finally:
            blocker_release.set()
            await occupier

        # Also test executor submission failure (run_in_executor raises RuntimeError synchronously):
        orig_run_in_exec = loop.run_in_executor

        def boom_executor(*args, **kwargs):
            raise RuntimeError('executor shut down')

        monkeypatch.setattr(loop, 'run_in_executor', boom_executor)
        try:
            with pytest.raises(Exception):
                await svc.start_async({'text': 'submit fails'})
            assert svc.active == {}
            assert svc._entries == {}
        finally:
            monkeypatch.setattr(loop, 'run_in_executor', orig_run_in_exec)

        # Verify slot is healthy and accepts a fresh run!
        monkeypatch.setattr(svc, '_prepare_start', orig_prepare)
        async def quick_compile(*args, **kwargs):
            return {'state': 'succeeded'}
        monkeypatch.setattr(compiler, 'compile_intent', quick_compile)
        ok_resp = await svc.start_async({'text': 'fresh run after queued cancel'})
        run_task = svc.active.get(ok_resp['id'])
        if run_task is not None:
            await asyncio.wait_for(run_task, timeout=5.0)
        assert svc.active == {}

    asyncio.run(scenario())


def test_r2_03_cancelled_blocked_prep_holds_slot_until_worker_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R2-03: Cancelling a blocked prep thread holds busy=1 and cleanup_done=False until the worker actually exits."""
    from fastapi import HTTPException

    svc = FactoryIntentService(tmp_path / 'r2-03', ontology_dir=ONTO_ROOT)
    svc._cancel_drain_timeout_s = 0.05
    prep_entered = threading.Event()
    prep_release = threading.Event()
    prep_exited = threading.Event()
    orig_prepare = svc._prepare_start

    def blocking_prepare(payload, directory, cancelled, commit_prep):
        prep_entered.set()
        try:
            prep_release.wait(timeout=5.0)
            return orig_prepare(payload, directory, cancelled, commit_prep)
        finally:
            prep_exited.set()

    monkeypatch.setattr(svc, '_prepare_start', blocking_prepare)

    async def scenario():
        start_task = asyncio.create_task(svc.start_async({'text': 'blocked prep test'}))
        while not prep_entered.is_set():
            await asyncio.sleep(0.01)
        run_id = next(iter(svc.active))
        entry = svc._entries[run_id]

        # Cancel while prep worker thread is still blocked!
        await svc.cancel_async(run_id)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start_task, timeout=2.0)

        # While prep thread is STILL running: busy=1, pending=1, cleanup_done=False, new start MUST get 409!
        assert not prep_exited.is_set()
        assert run_id in svc.active
        assert len(entry.pending_workers()) == 1
        assert not entry.cleanup_done.is_set()
        with pytest.raises(HTTPException) as conflict:
            await svc.start_async({'text': 'must not overlap live prep thread'})
        assert conflict.value.status_code == 409

        # Unblock prep worker thread -> deferred release drains cleanly and frees the slot!
        prep_release.set()
        await asyncio.wait_for(entry.cleanup_done.wait(), timeout=3.0)
        assert prep_exited.is_set()
        assert entry.pending_workers() == []
        assert svc.active == {}
        assert run_id not in svc._entries
        assert not (svc.root / run_id).exists()

    asyncio.run(scenario())


def test_r2_04_http_fallback_preserves_compiler_failed_telemetry_and_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R2-04: When an uncaught exception escapes compile_intent into HTTP _runner, persisted started & telemetry survive."""
    orig_call_run_cli = compiler._call_run_cli

    def explode_on_verify(args, *, onto=None, timeout=120, cancel_event=None):
        if args and args[0] == 'verify':
            raise TimeoutError('verify subprocess timed out')
        return orig_call_run_cli(args, onto=onto, timeout=timeout, cancel_event=cancel_event)

    monkeypatch.setattr(compiler, '_call_run_cli', explode_on_verify)

    async def ok_invoke(prompt: str, system: str) -> dict[str, Any]:
        return {
            'text': _preload_decision_text(),
            'model': 'r2-04-model',
            'usage': {'input_tokens': 42, 'output_tokens': 11, 'total_tokens': 53},
        }

    root = tmp_path / 'r2-04-http'
    client, svc = _make_client(root, invoke=ok_invoke)
    with client:
        resp = client.post(
            RUNS,
            json={'text': _preload_request_text()},
            headers=ORIGIN,
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()['id']
        deadline = time.monotonic() + 60.0
        det: dict[str, Any] = {}
        while time.monotonic() < deadline:
            det = client.get(f'{RUNS}/{run_id}').json()
            if det['status']['state'] not in {'pending', 'running'} and not svc.active:
                break
            time.sleep(0.1)

    status = json.loads((root / run_id / 'status.json').read_text(encoding='utf-8'))
    assert status['state'] == 'failed', status
    assert 'verify subprocess timed out' in (status.get('error') or ''), status
    assert isinstance(status.get('started'), (int, float)), status
    assert isinstance(status.get('finished'), (int, float)), status
    assert isinstance(status.get('telemetry'), dict), status
    assert status['telemetry']['model_calls'] == 1, status['telemetry']
    assert status['telemetry']['model'] == 'r2-04-model', status['telemetry']
    record = json.loads((root / run_id / 'intent-record.json').read_text(encoding='utf-8'))
    assert record['outcome'] == 'failed'
    assert record['telemetry']['model_calls'] == 1


def test_r2_05_single_cancel_during_blocked_preset_emits_cancelled_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R2-05: A single cancel during blocked preset verify emits intent.cancelled and writes terminal state once."""
    verify_entered = threading.Event()
    orig_call_run_cli = compiler._call_run_cli
    orig_write = compiler._write
    cancelled_status_writes: list[dict[str, Any]] = []

    def spy_write(path: Path, data: Any):
        if Path(path).name == 'status.json' and isinstance(data, dict) and data.get('state') == 'cancelled':
            cancelled_status_writes.append(dict(data))
        return orig_write(path, data)

    def blocking_preset_cli(args, *, onto=None, timeout=120, cancel_event=None):
        if args and args[0] == 'verify':
            verify_entered.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise compiler.RunCancelledError('Intent compilation cancelled')
                time.sleep(0.01)
        return orig_call_run_cli(args, onto=onto, timeout=timeout, cancel_event=cancel_event)

    monkeypatch.setattr(compiler, '_write', spy_write)
    monkeypatch.setattr(compiler, '_call_run_cli', blocking_preset_cli)

    root = tmp_path / 'r2-05-preset'
    client, svc = _make_client(root)
    with client:
        r_start = client.post(RUNS, json={'preset_id': 'muse-nvfp4-preload'}, headers=ORIGIN)
        assert r_start.status_code == 202, r_start.text
        run_id = r_start.json()['id']
        assert verify_entered.wait(timeout=10.0)

        r_cancel = client.post(f'{RUNS}/{run_id}/cancel', headers=ORIGIN)
        assert r_cancel.status_code == 200, r_cancel.text
        assert r_cancel.json()['state'] == 'cancelled'

        # Wait until background task and workers finish completely.
        deadline = time.monotonic() + 5.0
        while svc.active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc.active == {}

    status = json.loads((root / run_id / 'status.json').read_text(encoding='utf-8'))
    assert status['state'] == 'cancelled', status
    assert len(cancelled_status_writes) == 1, cancelled_status_writes
    events = [
        json.loads(line)
        for line in (root / run_id / 'footage.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    cancelled_events = [e for e in events if e.get('event') == 'intent.cancelled']
    assert len(cancelled_events) == 1, cancelled_events


def test_r2_06_outer_except_block_does_not_double_count_model_calls(tmp_path: Path):
    """A-R2-06: Calling compile_intent inside an active outer except block records 1 model call as 1 (never 2)."""
    calls = 0

    async def single_call_invoke(prompt: str, system: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            'text': _preload_decision_text(),
            'model': 'fake-r2-06-model',
            'usage': {'input_tokens': 100, 'output_tokens': 25, 'total_tokens': 125},
        }

    async def invoke_from_except() -> dict[str, Any]:
        try:
            raise RuntimeError('unrelated outer error')
        except RuntimeError:
            return await compiler.compile_intent(
                _preload_request_text(),
                tmp_path / 'r2-06-run',
                slug='r2-06',
                ontology_dir=ONTO_ROOT,
                invoke=single_call_invoke,
                rounds=1,
            )

    status = asyncio.run(invoke_from_except())
    assert status['state'] == 'succeeded', status
    assert calls == 1
    assert status['telemetry']['model_calls'] == 1, status['telemetry']
    round_res = json.loads((tmp_path / 'r2-06-run' / 'rounds' / '1' / 'result.json').read_text(encoding='utf-8'))
    assert round_res['model_calls'] == 1, round_res


def test_r3_01_concurrent_cancel_returns_single_200_and_stage0_mark_compiled_holds_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A-R3-01: 20 concurrent cancels return strictly one 200 + 19x 409; blocked Stage-0 mark_compiled holds busy=1 across repeat cancels."""
    from fastapi import HTTPException

    # Part A: 20 concurrent cancel_async calls on one active run -> strictly 1x 200 and 19x 409!
    started = asyncio.Event()

    async def slow_compile(*args, **kwargs):
        started.set()
        await asyncio.sleep(30)
        return {'state': 'succeeded'}

    monkeypatch.setattr(compiler, 'compile_intent', slow_compile)
    svc = FactoryIntentService(tmp_path / 'r3-01-concurrent', ontology_dir=ONTO_ROOT)

    async def part_a():
        resp = await svc.start_async({'text': 'concurrent cancel storm'})
        rid = resp['id']
        await asyncio.wait_for(started.wait(), timeout=2.0)

        results = await asyncio.gather(
            *(svc.cancel_async(rid) for _ in range(20)),
            return_exceptions=True,
        )
        ok_results = [r for r in results if isinstance(r, dict) and r.get('state') == 'cancelled']
        conflict_results = [
            r for r in results if isinstance(r, HTTPException) and r.status_code == 409
        ]
        assert len(ok_results) == 1, results
        assert len(conflict_results) == 19, results
        assert svc.active == {}

    asyncio.run(part_a())

    # Part B: Stage-0 mark_compiled blocked -> 1st cancel (200), 2nd cancel (409), and even a 2nd direct task.cancel()
    # MUST keep busy=1 and cleanup_done=False until mark_compiled + rollback worker threads actually exit!
    s0_root = tmp_path / 'r3-01-stage0'
    svc2 = FactoryIntentService(s0_root, ontology_dir=ONTO_ROOT)
    svc2._cancel_drain_timeout_s = 0.05
    stage0_smoke = (
        'Build a reproducible linux/arm64 llama.cpp engine candidate from the pinned source for the '
        'MiMo-V2.6-Flash-MOPD MXFP4 baseline on DGX Spark. Ship the identified engine and receipts. '
        'Use one bounded build with existing defaults and one version probe on the delivered image. '
        'No source edits, 1 GiB cgroup peak memory probe.'
    )
    rec = svc2.stage0_store.create_plan({'text': stage0_smoke, 'slug': 'r3-01-mark'})
    svc2.stage0_store.confirm(rec['id'], {'lock': True})
    sid = rec['id']

    orig_mark = svc2.stage0_store.mark_compiled
    mark_entered = threading.Event()
    mark_release = threading.Event()
    mark_exited = threading.Event()

    def blocked_mark(session_id: str, intent_id: str) -> str | None:
        try:
            prev = orig_mark(session_id, intent_id)
            mark_entered.set()
            mark_release.wait(timeout=5.0)
            return prev
        finally:
            mark_exited.set()

    monkeypatch.setattr(svc2.stage0_store, 'mark_compiled', blocked_mark)

    async def part_b():
        compile_task = asyncio.create_task(svc2.stage0_compile(sid, {}))
        while not mark_entered.is_set():
            await asyncio.sleep(0.01)
        assert len(svc2.active) == 1
        rid = next(iter(svc2.active))
        entry = svc2._entries[rid]

        # 1st cancel -> returns 200 after short drain timeout, while mark_compiled is STILL blocked (busy=1!).
        c1 = await svc2.cancel_async(rid)
        assert c1['state'] == 'cancelled'
        assert not mark_exited.is_set()
        assert rid in svc2.active
        assert not entry.cleanup_done.is_set()
        assert len(entry.pending_workers()) >= 1

        # 2nd cancel -> MUST return 409 AND MUST NOT release busy=1 or set cleanup_done=True!
        with pytest.raises(HTTPException) as exc2:
            await svc2.cancel_async(rid)
        assert exc2.value.status_code == 409
        assert rid in svc2.active
        assert not entry.cleanup_done.is_set()

        # Even cancelling compile_task a 2nd time directly (breaking out of shield) MUST still hold busy=1!
        compile_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(compile_task, timeout=2.0)
        assert not mark_exited.is_set()
        assert rid in svc2.active
        assert not entry.cleanup_done.is_set()

        # Concurrent start MUST still be rejected with 409 while worker thread is alive!
        with pytest.raises(HTTPException) as exc_start:
            await svc2.start_async({'text': 'cannot overlap live mark_compiled thread'})
        assert exc_start.value.status_code == 409

        # Now unblock mark_compiled -> rollback runs cleanly, deferred release frees slot!
        mark_release.set()
        await asyncio.wait_for(entry.cleanup_done.wait(), timeout=5.0)
        assert mark_exited.wait(timeout=5.0)
        assert entry.pending_workers() == []
        assert svc2.active == {}
        assert svc2.stage0_store.get(sid)['compiled_intent_id'] is None
        assert not (svc2.root / rid).exists()

    asyncio.run(part_b())


def test_r3_02_http_cancel_preserves_round1_and_round2_inflight_telemetry_and_record_outcome(tmp_path: Path):
    """A-R3-02: HTTP cancel during blocked Round-1 or Round-2 model call persists matching model_calls & outcome='cancelled' in both status.json and intent-record.json with 1 intent.cancelled event."""
    # Case 1: Round-1 blocked HTTP cancel -> status & record BOTH model_calls==1, record.outcome=='cancelled', 1 event.
    r1_entered = threading.Event()

    async def r1_blocking_invoke(prompt: str, system: str) -> dict[str, Any]:
        r1_entered.set()
        await asyncio.sleep(30)
        return {'text': _preload_decision_text()}

    root1 = tmp_path / 'r3-02-round1'
    client1, svc1 = _make_client(root1, invoke=r1_blocking_invoke)
    with client1:
        start1 = client1.post(RUNS, json={'text': _preload_request_text()}, headers=ORIGIN)
        assert start1.status_code == 202, start1.text
        rid1 = start1.json()['id']
        assert r1_entered.wait(timeout=30.0)

        cancel1 = client1.post(f'{RUNS}/{rid1}/cancel', headers=ORIGIN)
        assert cancel1.status_code == 200, cancel1.text
        deadline = time.monotonic() + 5.0
        while svc1.active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc1.active == {}

    st1 = json.loads((root1 / rid1 / 'status.json').read_text(encoding='utf-8'))
    rec1 = json.loads((root1 / rid1 / 'intent-record.json').read_text(encoding='utf-8'))
    ev1 = [
        json.loads(line)
        for line in (root1 / rid1 / 'footage.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    assert st1['state'] == 'cancelled', st1
    assert st1['telemetry']['model_calls'] == 1, st1['telemetry']
    assert rec1['outcome'] == 'cancelled', rec1
    assert rec1['telemetry']['model_calls'] == 1, rec1['telemetry']
    assert len([e for e in ev1 if e.get('event') == 'intent.cancelled']) == 1, ev1

    # Case 2: Round-1 completes (parse error), Round-2 blocks -> HTTP cancel -> BOTH status & record model_calls==2,
    #         record.outcome=='cancelled', strictly 1 intent.cancelled event!
    r2_entered = threading.Event()
    call_count = 0

    async def r2_blocking_invoke(prompt: str, system: str) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                'text': 'not valid decision yaml',
                'model': 'r3-02-model',
                'usage': {'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60},
            }
        r2_entered.set()
        await asyncio.sleep(30)
        return {'text': _preload_decision_text()}

    root2 = tmp_path / 'r3-02-round2'
    client2, svc2 = _make_client(root2, invoke=r2_blocking_invoke)
    with client2:
        start2 = client2.post(RUNS, json={'text': _preload_request_text()}, headers=ORIGIN)
        assert start2.status_code == 202, start2.text
        rid2 = start2.json()['id']
        assert r2_entered.wait(timeout=30.0)

        cancel2 = client2.post(f'{RUNS}/{rid2}/cancel', headers=ORIGIN)
        assert cancel2.status_code == 200, cancel2.text
        deadline = time.monotonic() + 5.0
        while svc2.active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc2.active == {}

    st2 = json.loads((root2 / rid2 / 'status.json').read_text(encoding='utf-8'))
    rec2 = json.loads((root2 / rid2 / 'intent-record.json').read_text(encoding='utf-8'))
    ev2 = [
        json.loads(line)
        for line in (root2 / rid2 / 'footage.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    assert call_count == 2
    assert st2['state'] == 'cancelled', st2
    assert st2['telemetry']['model_calls'] == 2, st2['telemetry']
    assert st2['telemetry']['model'] == 'r3-02-model', st2['telemetry']
    assert rec2['outcome'] == 'cancelled', rec2
    assert rec2['telemetry']['model_calls'] == 2, rec2['telemetry']
    assert len([e for e in ev2 if e.get('event') == 'intent.cancelled']) == 1, ev2
