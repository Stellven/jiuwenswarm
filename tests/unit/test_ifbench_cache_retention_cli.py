"""Exercise the opt-in cache retention set through the IFBench CLI and audit proxy."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import takewhile
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest


@pytest.mark.parametrize('answer', ['7', '8'], ids=['valid', 'wrong-answer'])
def test_cache_retention_cli_records_streamed_requests(tmp_path, answer):
    previous_prompt = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, content_type='application/json'):
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == '/health':
                self.reply(b'{"status":"ok"}')
            elif self.path == '/props':
                self.reply(b'{"total_slots":1,"model_alias":"fixture"}')
            else:
                self.send_error(404)

        def do_POST(self):
            nonlocal previous_prompt
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/tokenize':
                content = body['content'].encode('utf-8')
                tokens = [int.from_bytes(content[i:i + 2], 'big') + 2 for i in range(0, len(content), 2)]
                if body.get('add_special'):
                    tokens.insert(0, 1)
                self.reply(json.dumps({'tokens': tokens}).encode())
                return
            if self.path != '/v1/completions':
                self.send_error(404)
                return
            prompt = body.get('prompt')
            if not isinstance(prompt, list) or not all(type(token) is int for token in prompt) or not body.get('stream'):
                self.send_error(400, 'Expected a streamed token-ID prompt')
                return
            cached = 0
            if body.get('cache_prompt') is True:
                shared = takewhile(lambda pair: pair[0] == pair[1], zip(previous_prompt, prompt))
                cached = sum(1 for _ in shared)
            previous_prompt = prompt
            events = [
                {'choices': [{'text': answer, 'finish_reason': None}]},
                {'choices': [{'text': '', 'finish_reason': 'stop'}], 'usage': {
                    'prompt_tokens': len(prompt), 'completion_tokens': 1,
                    'prompt_tokens_details': {'cached_tokens': cached},
                }},
            ]
            data = ''.join(f'data: {json.dumps(event)}\n\n' for event in events)
            self.reply((data + 'data: [DONE]\n\n').encode(), 'text/event-stream')

    checkpoint = tmp_path / 'fixture.gguf'
    checkpoint.write_bytes(b'fixture checkpoint')
    config = tmp_path / 'run.toml'
    output = tmp_path / 'runs'
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        config.write_text(f"""\
[server]
command = ['unused']
engine_name = 'llama.cpp fixture'
base_url = 'http://127.0.0.1:{server.server_port}'
model = 'fixture'
pid_match = 'cache-retention-test-unused-engine-pid'

[checkpoint]
path = {json.dumps(str(checkpoint))}
hash = true

[generation]
temperature = 0
seed = 1234

[sets.cache_retention]
benchmarks = ['cache_retention']
budget = {{}}

[cache_retention]
prefix_tokens = 256
pause_s = 0.4
pressure_requests = 1
max_tokens = 2
""", encoding='utf-8')
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            process = subprocess.run(
                [sys.executable, '-m', 'benchmarks.ifbench', 'run', '--config', str(config),
                 '--set', 'cache_retention', '--no-server', '--out', str(output)],
                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=20,
            )
        finally:
            server.shutdown()
            worker.join(timeout=2)

    report_path, = output.glob('*/report.json')
    report = json.loads(report_path.read_text(encoding='utf-8'))
    manifest = json.loads(report_path.with_name('manifest.json').read_text())
    assert manifest['cache_retention']['identity'] == 'declared external'
    assert report['comparable'] is False
    if answer != '7':
        assert process.returncode == 1
        assert report['status'].startswith('incomplete')
        result, = report['benchmarks']
        assert result['comparison']['reuse_observed'] is None
        assert all(not r['correct'] and r['error'] for r in result['requests'])
        assert report_path.with_name('requests.jsonl').is_file()
        return

    assert process.returncode == 0, process.stdout + process.stderr
    assert report['status'] == 'completed'
    assert not report.get('probe')
    assert [(row['benchmark'], row['outcome']) for row in report['benchmarks']] == [('cache_retention', 'ok')]

    requests = [json.loads(line) for line in report_path.with_name('requests.jsonl').read_text(encoding='utf-8').splitlines()]
    assert report['request_summary']['requests'] == len(requests) == 12
    for row in requests:
        assert row['endpoint'] == '/v1/completions'
        assert row['ok'] and row['stream_completed'] and row['text'] == '7'
        assert 0 <= row['ttft_s'] <= row['elapsed_s']
        assert row['input_tokens'] == len(row['request']['prompt']) and row['output_tokens'] == 1
    cached = [row['usage']['prompt_tokens_details']['cached_tokens'] for row in requests]
    assert min(cached) == 0 < max(cached)

    # All comparisons share a fixed output budget and an independently cold prime.
    bodies = [row['request'] for row in requests]
    assert all(b['max_tokens'] == 2 and b['id_slot'] == 0 for b in bodies)
    warmup, p1, control, p2, shared, p3, paused, p4, traffic, pressure, p5, rewrite = bodies
    assert warmup['cache_prompt'] is False
    for prime in [p1, p2, p3, p4, p5]:
        assert prime == p1 and prime['cache_prompt'] is False and len(prime['prompt']) == 256
    assert shared == paused == pressure
    assert shared['prompt'][:256] == p1['prompt']
    question = shared['prompt'][256:]
    assert question and rewrite['prompt'][-len(question):] == question
    assert len(rewrite['prompt']) < len(shared['prompt']) == len(control['prompt'])
    assert control['prompt'][:256] != p1['prompt'] != traffic['prompt']
    result, = report['benchmarks']
    assert result['comparison']['reuse_observed'] is True
    assert result['comparison']['pressure_changed_reuse'] is True
    assert result['comparison']['rewrite_input_delta'] < 0
    assert result['comparison']['pressure_delta_tokens'] == 1 - 256  # shared BOS only
    assert result['engine']['total_slots'] == 1
    assert result['settings']['fixture'] == 'ifbench.cache-retention/1'
    saved = report_path.with_name(result['requests_file']).read_text().splitlines()
    assert [json.loads(line) for line in saved] == result['requests']
    assert [row['cached_prompt_tokens'] for row in result['requests']] == cached
    assert all(r['memory_status'] == 'unavailable' and r['peak_rss_gib'] is None for r in result['requests'])
    assert all(r['correct'] and not r['error'] for r in result['requests'])
    assert 'Prompt cache retention' in report_path.with_name('report.md').read_text()
