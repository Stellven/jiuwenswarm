"""Stage-1 resource grounding, real compiler tool receipts, and HTTP upload boundaries."""
import asyncio
import base64
import json
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.factory import footage, intent_compiler as compiler
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes


EXAMPLES = compiler.ontology_root() / 'compiler' / 'examples'
DEMO = EXAMPLES / 'muse-nvfp4-task-input-demo'
PRELOAD = EXAMPLES / 'muse-nvfp4-preload'
RUNS = '/api/factory/intent/runs'
ORIGIN = {'Origin': 'http://testserver'}
QUOTE = 'Keep the startup cache entries evictable.'
LONG_DOC = '# Policy\n' + (QUOTE + '\n') * 650


def load(path):
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def client_for(root, invoke=None):
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root, invoke=invoke))
    return TestClient(app)


def test_ground_all_cli_resource_specs(tmp_path):
    note = tmp_path / 'Design Notes.md'
    note.write_text(LONG_DOC, encoding='utf-8')
    code = tmp_path / 'engine'
    code.mkdir()
    (code / 'README.md').write_text('Local engine snapshot', encoding='utf-8')
    run = tmp_path / 'run'
    # This case exercises grounding only. The Tier-1 HTTP test drives verification.
    asyncio.run(compiler.compile_intent(
        load(PRELOAD / 'request.json')['description'], run,
        docs=[{'path': note, 'role': 'design_spec'}],
        datasets=[{'id': 'ranking', 'role': 'calibration_ranking', 'satisfies_need': 'N-ranking',
                   'path': DEMO / 'datasets' / 'expert-ranking-smoke.json'}],
        code_dir={'path': code, 'id': 'engine', 'role': 'reference_impl'}, rounds=0,
    ))
    resources = load(run / 'request.json')['workspace_resources']
    assert resources['documents'][0]['id'] == 'doc-design-notes'
    assert len(load(run / 'extracted_docs' / 'doc-design-notes.chunks.json')['chunks']) > 1
    assert resources['datasets'][0]['usage_scope'] == 'smoke_only'
    assert resources['datasets'][0]['satisfies_need'] == 'N-ranking'
    assert resources['code_dir']['id'] == 'engine'
    assert resources['code_dir']['role'] == 'reference_impl'
    assert str(tmp_path) not in str(resources).replace('\\\\', '\\')


def test_task_bundle_precedes_input_and_legacy_text_still_compiles(tmp_path):
    async def compile_example(example, **kwargs):
        async def invoke(prompt, system):
            assert '## Resource Digest Schema' not in prompt
            return {'text': (example / 'decision.yaml').read_text(encoding='utf-8')}

        return await compiler.compile_intent(directory=tmp_path / example.name, invoke=invoke, **kwargs)

    result = asyncio.run(compile_example(DEMO, text_or_input={'ignored': True}, task_dir=DEMO))
    assert result['state'] == 'succeeded', result
    assert result['request_id'] == DEMO.name
    result = asyncio.run(compile_example(PRELOAD, text_or_input=load(PRELOAD / 'request.json')['description']))
    assert result['state'] == 'succeeded', result
    assert [preset['id'] for preset in compiler.presets()] == list(compiler.OFFICIAL_TASK_ORDER)
    assert len(compiler.OFFICIAL_TASK_ORDER) == 4


def test_http_upload_read_digest_and_verified_contract(tmp_path):
    prompts = []
    digest = {
        'schema': 'intent.resource-digest/1', 'doc_id': 'policy', 'template': 'spec_constraints',
        'chunks_covered': ['C1'], 'items': [{'chunk_id': 'C1', 'locator': 'Policy',
            'category': 'policy_decision', 'statement': QUOTE, 'verbatim_quote': QUOTE}],
    }
    actions = iter([
        'inspect_types: [expert-cache]',
        'read_doc: policy',
        json.dumps({'read_doc': [{'doc_id': 'policy', 'chunk': 'C1'}, {'doc_id': 'policy', 'offset': 0, 'limit': 70}]}),
        json.dumps({'check_digest': digest, 'strict': True}),
        json.dumps({'check_digest': [digest], 'strict': False}),
        (PRELOAD / 'decision.yaml').read_text(encoding='utf-8'),
    ])

    async def invoke(prompt, system):
        prompts.append(prompt)
        return {'text': next(actions)}

    pdf = (DEMO / 'docs' / 'muse-nvfp4-brief.pdf').read_bytes()
    payload = {
        'text': load(PRELOAD / 'request.json')['description'],
        'docs': [{'id': 'policy', 'role': 'design_spec', 'filename': 'policy.md', 'content': LONG_DOC},
                 {'filename': 'brief.pdf', 'content_base64': base64.b64encode(pdf).decode()}],
        'datasets': [{'filename': 'examples.jsonl', 'role': 'quality_eval', 'content': '{"prompt":"test"}\n'}],
    }
    with client_for(tmp_path, invoke) as client:
        response = client.post(RUNS, json=payload, headers=ORIGIN)
        assert response.status_code == 202, response.text
        run_id = response.json()['id']
        url = f'{RUNS}/{run_id}'
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            detail = client.get(url).json()
            if detail['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(.2)
        assert detail['status']['state'] == 'succeeded', detail['status']
        assert detail['planner_compatible'] and '0 findings' in detail['check_txt']
        assert len(detail['rounds']) == 1 and detail['rounds'][0]['layer'] == 'passed'
        assert detail['rounds'][0]['tool_calls'] == detail['tool_calls']
        calls = detail['tool_calls']
        assert [c['kind'] for c in calls] == ['inspect_types', 'read_doc', 'read_doc', 'read_doc', 'check_digest', 'check_digest']
        assert [c['ok'] for c in calls] == [True, True, True, True, False, True]
        assert all(c['args_summary'] and c['output_preview'] for c in calls)
        assert 'DIGEST FAILED' in prompts[-2]
        assert '## Resource Digest Schema' in prompts[0] and 'DIGEST OK' in prompts[-1]
        assert '=== policy C1' in prompts[-1]
        resources = detail['workspace_resources']
        assert [d['format'] for d in resources['documents']] == ['md', 'pdf']
        assert resources['datasets'][0]['usage_scope'] == 'partial'
        run = tmp_path / run_id
        assert load(run / 'contract.yaml')['workspace_resources'] == resources
        assert load(run / 'intent-record.json')['tool_calls'] == calls
        assert load(run / 'rounds' / '1' / 'result.json')['returncode'] == 0
        assert (run / 'uploads' / 'docs' / 'brief.pdf').read_bytes() == pdf
        assert (run / 'extracted_docs' / 'policy.receipt.json').is_file()
        events = [event['event'] for event in footage.read_footage(run)]
        assert events.count('intent.doc_read') == 3 and events.count('intent.digest_checked') == 2
        for route in [url, url + '/footage', url + '/contract.yaml', RUNS]:
            body = client.get(route).text
            for path in (tmp_path, compiler.ontology_root()):
                assert str(path).replace('\\', '/') not in body.replace('\\\\', '/').replace('\\', '/')


@pytest.mark.parametrize('fields', [
    {'docs': [{'filename': f, 'content': 'x'}]} for f in ('', 'tool.exe', '../../evil.md', '..\\evil.md')
] + [
    {'docs': [{'filename': 'a.pdf', 'content_base64': '?'}]},
    {'docs': [{'filename': 'a.md', 'role': 'unsupported', 'content': 'a'}]},
    {'datasets': [{'filename': 'a.csv', 'id': '../data', 'content': 'a'}]},
    {'task_dir': 'no-such-task-directory'}, {'code_dir': {'path': 'no-such-code-directory'}},
])
def test_invalid_upload_never_starts(tmp_path, fields):
    root = tmp_path / 'intents'
    with client_for(root) as client:
        result = client.post(RUNS, json={'text': 'request', **fields}, headers=ORIGIN)
        assert result.status_code == 400
        assert not root.exists()


@pytest.mark.parametrize('sizes', [[10 * 1024**2 + 1], [9 * 1024**2] * 3], ids=['per-file', 'aggregate'])
def test_upload_limits(tmp_path, sizes):
    root = tmp_path / 'intents'
    with client_for(root) as client:
        result = client.post(RUNS, headers=ORIGIN, json={'text': 'request', 'docs': [
            {'filename': f'{n}.txt', 'content': 'x' * size} for n, size in enumerate(sizes)]})
        assert result.status_code == 400 and not root.exists()


def test_repeated_invalid_reads_stop_at_round_budget(tmp_path):
    async def invoke(prompt, system):
        return {'text': 'read_doc: ../not-a-document-id'}

    status = asyncio.run(compiler.compile_intent('Read a reference document', tmp_path, rounds=1, invoke=invoke))
    assert status['state'] == 'failed'
    result = load(tmp_path / 'rounds' / '1' / 'result.json')
    assert result['layer'] == 'parse' and 'limit' in result['errors']
    assert len(result['tool_calls']) == compiler.MAX_TOOL_TURNS_PER_ROUND
    assert not any(call['ok'] for call in result['tool_calls'])


def test_run_status_write_survives_a_reader_holding_the_file(tmp_path):
    status = tmp_path / 'status.json'
    compiler._write(status, {'state': 'pending'})
    reader = status.open('rb')
    release = threading.Timer(0.2, reader.close)
    release.start()
    try:
        compiler._write(status, {'state': 'running'})
    finally:
        release.join()
        reader.close()
    assert json.loads(compiler.read_run_text(status)) == {'state': 'running'}
    assert not list(tmp_path.glob('*.tmp'))
