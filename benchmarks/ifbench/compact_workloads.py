"""Portable compact Muse workloads; no third-party Python imports.

Run this file directly from benchmark output directories. Performance uses
llama.cpp's /tokenize API and token-ID completion prompts; unsupported APIs or
different observed token counts fail explicitly. RULER uses the frozen two-task
input and the single-response substring scoring of the archived lm-eval RULER
common_utils.py (see data/compact-ruler-provenance.json).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import time
import urllib.request


def _post(base_url, endpoint, body, timeout):
    request = urllib.request.Request(
        base_url.rstrip('/') + endpoint, data=json.dumps(body).encode(),
        headers={'Content-Type': 'application/json'})
    return urllib.request.urlopen(request, timeout=timeout)


def _write(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def performance(base_url, model, filler, repeats=3, timeout=7200, output='performance.json'):
    """Measure exactly 512 input / 32 output tokens; warm-up is a separate job."""
    if repeats < 1:
        raise ValueError('repeats must be positive')
    seed = Path(filler).read_text(encoding='utf-8').strip()
    if not seed:
        raise ValueError('The pinned filler is empty')
    # Include the model's BOS once, then pass the exact IDs back to its tokenizer.
    # https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
    with _post(base_url, '/tokenize', {'content': (seed + '\n') * 32, 'add_special': True}, timeout) as response:
        tokens = json.load(response).get('tokens')
    if (not isinstance(tokens, list) or len(tokens) < 512
            or any(not isinstance(token, int) or isinstance(token, bool) for token in tokens)):
        raise ValueError('The engine must provide at least 512 integer token IDs through /tokenize')
    records = []
    for _ in range(repeats):
        body = {'model': model, 'prompt': tokens[:512], 'max_tokens': 32,
                'stream': True, 'stream_options': {'include_usage': True},
                'temperature': 0, 'seed': 1234, 'cache_prompt': False, 'ignore_eos': True}
        started = time.monotonic()
        events, usage, timings, finish_reason, done = [], None, None, None, False
        with _post(base_url, '/v1/completions', body, timeout) as response:
            for line in response:
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                if data == b'[DONE]':
                    done = True
                    break
                if not data:
                    continue
                event = json.loads(data)
                events.append(event)
                usage = event.get('usage') or usage
                timings = event.get('timings') or timings
                for choice in event.get('choices') or []:
                    finish_reason = choice.get('finish_reason') or finish_reason
        row = {'request': body, 'events': events, 'usage': usage, 'timings': timings,
               'elapsed_s': time.monotonic() - started, 'stream_completed': done,
               'finish_reason': finish_reason}
        records.append(row)
        _write(output, {'scope': '512 input / 32 output tokens; no in-window warm-up', 'requests': records})
        if (not done or not isinstance(usage, dict) or usage.get('prompt_tokens') != 512
                or usage.get('completion_tokens') != 32 or not isinstance(timings, dict)
                or timings.get('prompt_n') != 512 or timings.get('predicted_n') != 32
                or not _number(timings.get('predicted_ms')) or timings['predicted_ms'] <= 0):
            raise ValueError('Performance request lacks a completed stream, exact 512/32 usage or engine timings')
    return records


def ruler_score(prediction, references):
    """The archived RULER scorer on one prediction and its reference strings."""
    cleaned = re.sub(r'[\x00-\x1f]', '\n', prediction.strip()).strip().lower()
    return sum(reference.lower() in cleaned for reference in references) / len(references)


def ruler(base_url, model, inputs, timeout=7200):
    rows = [json.loads(line) for line in Path(inputs).read_text(encoding='utf-8').splitlines() if line.strip()]
    if len(rows) != 2 or {row.get('task') for row in rows} != {'niah_single_2', 'ruler_qa_hotpot'}:
        raise ValueError('Compact RULER requires exactly the frozen niah_single_2 and ruler_qa_hotpot tasks')
    raw, results = [], {}
    for row in rows:
        if (not isinstance(row.get('prompt'), str) or not row['prompt']
                or not isinstance(row.get('references'), list) or not row['references']
                or any(not isinstance(ref, str) or not ref for ref in row['references'])):
            raise ValueError('Each frozen RULER input needs a prompt and nonempty reference strings')
        body = {'model': model, 'prompt': row['prompt'], 'max_tokens': 128,
                'temperature': 0, 'seed': 1234, 'cache_prompt': False, 'stop': ['\nQuestion:']}
        started = time.monotonic()
        with _post(base_url, '/v1/completions', body, timeout) as response:
            reply = json.load(response)
        choices = reply.get('choices') or []
        choice = choices[0] if choices else {}
        prediction = choice.get('text')
        actual = (reply.get('usage') or {}).get('prompt_tokens')
        truncated = choice.get('finish_reason') == 'length'
        record = {'task': row['task'], 'dataset_row': row.get('dataset_row'),
                  'request': body, 'response': reply, 'elapsed_s': time.monotonic() - started,
                  'actual_input_tokens': actual, 'truncated': truncated}
        raw.append(record)
        Path('ruler-raw.jsonl').write_text(''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in raw), encoding='utf-8')
        if (not _number(actual) or not 1800 <= actual <= 2306
                or not isinstance(prediction, str) or not choice.get('finish_reason') or truncated):
            raise ValueError('RULER request must finish naturally with 1800..2306 observed input tokens')
        results[row['task']] = {'selected_sample_match': ruler_score(prediction, row['references']),
                                'actual_input_tokens': actual, 'truncated': 0}
    document = {'results': results, 'scope': 'two frozen RULER requests near 2K actual input; not full-suite accuracy'}
    _write('results_compact_ruler.json', document)
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='workload', required=True)
    for name in ('performance', 'ruler'):
        sub = subparsers.add_parser(name)
        sub.add_argument('--base-url', required=True)
        sub.add_argument('--model', required=True)
        sub.add_argument('--timeout', type=float, default=7200)
        if name == 'performance':
            sub.add_argument('--filler', required=True, type=Path)
            sub.add_argument('--repeats', type=int, default=3)
            sub.add_argument('--output', default='performance.json', type=Path)
        else:
            sub.add_argument('--inputs', required=True, type=Path)
    args = parser.parse_args(argv)
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error('--timeout must be positive and finite')
    if args.workload == 'performance':
        performance(args.base_url, args.model, args.filler, args.repeats, args.timeout, args.output)
    else:
        ruler(args.base_url, args.model, args.inputs, args.timeout)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
