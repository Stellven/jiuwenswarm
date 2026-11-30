import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jiuwenswarm.factory.store import Store
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService, attach_factory_routes


def bench_client(directory, **settings):
    app = FastAPI()
    attach_factory_routes(app, service=FactoryHttpService(roots=[], engine_bench_root=directory, **settings))
    return TestClient(app)


def test_unconfigured_engine_bench_is_unavailable(monkeypatch):
    monkeypatch.delenv('FACTORY_ENGINE_BENCH_ROOT', raising=False)
    client = bench_client(None)
    assert client.get('/api/factory/engine-bench').json() == {'schema': 'engine-bench/1', 'status': 'unavailable', 'rows': []}
    assert client.get('/api/factory/engine-bench/readme').status_code == 404


def test_engine_bench_only_reads_normalized_rows(tmp_path):
    directory = tmp_path / 'bench'
    client = bench_client(directory)
    url = '/api/factory/engine-bench'
    assert client.get(url).json() == {'schema': 'engine-bench/1', 'status': 'unavailable', 'rows': []}
    assert client.get(url, params={'path': '/etc/passwd'}).status_code == 400
    assert client.post(url, json={}).status_code == 405

    directory.mkdir(parents=True)
    external = tmp_path / 'private'
    external.write_text('secret contents', encoding='utf-8')
    dataset = directory / 'engine-bench.jsonl'
    dataset.symlink_to(external)
    assert client.get(url).status_code == 422
    dataset.unlink()

    row = {'schema': 'engine-bench/1', 'kind': 'performance', 'id': 'example',
           'source': {'path': str(external), 'line': 7}, 'quiet': {'eligible': False, 'reason': 'Host load'},
           'metrics': {'ttft_ms': 1024},
           'launch_verdict': {'status': 'excluded', 'reasons': ['runner']},
           'corrected_verdict': {'status': 'accepted', 'reasons': []}, 'raw': {'text': 'raw request contents', 'client_ttft_ms': 1024}}
    dataset.write_text(json.dumps(row) + '\n', encoding='utf-8')
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.json()['rows'] == [
        {key: value for key, value in row.items() if key != 'raw'} | {'source_excerpt': {'client_ttft_ms': 1024}},
    ]
    assert 'raw request contents' not in response.text
    assert 'secret contents' not in response.text
    dataset.write_text(json.dumps(row) + '\ninvalid', encoding='utf-8')
    assert client.get(url).status_code == 422

def test_engine_bench_documents_use_fixed_plain_text_resources(tmp_path):
    directory = tmp_path / 'bench'
    directory.mkdir(parents=True)
    client = bench_client(directory)
    for slug, filename in [('readme', 'README.md'), ('method-history', 'strict-history.md')]:
        url = '/api/factory/engine-bench/' + slug
        document = directory / filename
        assert client.get(url).status_code == 404
        assert client.get(url, params={'path': '/etc/passwd'}).status_code == 400
        assert client.post(url, json={}).status_code == 405
        document.symlink_to('/etc/passwd')
        assert client.get(url).status_code == 422
        document.unlink()
        document.write_text(f'<script>{filename}</script>', encoding='utf-8')
        response = client.get(url)
        assert response.text == f'<script>{filename}</script>'
        assert response.headers['Content-Type'].startswith('text/plain')
        assert response.headers['X-Content-Type-Options'] == 'nosniff'
        assert response.headers['Cache-Control'] == 'no-store'
    assert client.get('/api/factory/engine-bench/report.json').status_code == 404

def test_metadata_marks_report_arms_and_runs_advertise_the_dataset(tmp_path):
    directory = tmp_path / 'bench'
    directory.mkdir()
    rows = [dict(schema='engine-bench/1', id=f'cell-{arm}', kind='performance', run='final', arm=arm,
                 source={'path': 'report.json'}, metrics={'ttft_ms': 1000 if arm == 'A' else 500})
            for arm in ('A', 'B', 'X')]
    (directory / 'engine-bench.jsonl').write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
    meta = dict(title='Engine Report', headline='3 of 3 nodes complete', method=['Medians of warm requests.', 7],
                runs={'final': 'Final benchmark'}, extra='ignored',
                arms=[dict(run='final', arm='A', role='baseline', title='A · reference'),
                      dict(run='final', arm='B', role='candidate', title='B · candidate'),
                      dict(run='final', arm='X', role='unknown'), dict(arm='B')])
    (directory / 'engine-bench.meta.json').write_text(json.dumps(meta), encoding='utf-8')
    runs = tmp_path / 'runs'
    for task_id in ('benchmarked', 'other'):
        with Store(runs / task_id) as store:
            store.create_task(dict(task_id=task_id, objective='x', budget={}, source={}))
    client = bench_client(directory, engine_bench_tasks='benchmarked')
    app = FastAPI()
    attach_factory_routes(app, service=FactoryHttpService(roots=[runs], engine_bench_root=directory,
                                                          engine_bench_tasks=['benchmarked']))
    listed = {run['task_id']: run for run in TestClient(app).get('/api/factory/runs').json()['runs']}
    assert listed['benchmarked']['engine_bench'] is True and 'engine_bench' not in listed['other']

    result = client.get('/api/factory/engine-bench').json()
    assert result['report'] == dict(title='Engine Report', headline='3 of 3 nodes complete',
                                    method=['Medians of warm requests.'], runs={'final': 'Final benchmark'},
                                    arms=[dict(run='final', arm='A', role='baseline', title='A · reference'),
                                          dict(run='final', arm='B', role='candidate', title='B · candidate')])
    marked = {row['arm']: (row.get('role'), row.get('arm_title')) for row in result['rows']}
    assert marked == {'A': ('baseline', 'A · reference'), 'B': ('candidate', 'B · candidate'), 'X': (None, None)}
    assert 'delivery' not in result
    (directory / 'engine-bench.meta.json').write_text('[]', encoding='utf-8')
    assert client.get('/api/factory/engine-bench').status_code == 422
