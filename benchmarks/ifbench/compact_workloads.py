"""Portable compact benchmark workloads; no third-party Python imports.

Run this file directly from benchmark output directories. Performance supports
llama.cpp's /tokenize + token-ID exact mode (default) as well as standard
OpenAI-compatible text fallback (``--prompt-mode auto`` or ``text``) and
optional missing ``timings`` (``--allow-missing-timings``). RULER supports
parameterized token budgets, input-token bounds, task sets, stop strings, and
truncation handling while preserving the Muse frozen defaults.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import time
import urllib.error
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


def _parse_optional_seed(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError('seed must be an integer or "none"')
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text or text.lower() in {'none', 'null', 'off'}:
        return None
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f'seed must be an integer or "none", got {value!r}') from exc


def _build_text_prompt(seed_text, target_tokens):
    """Build deterministic filler text approximately matching target_tokens."""
    words = seed_text.split()
    if not words:
        raise ValueError('The pinned filler is empty')
    # English prose averages ~1.3 tokens per whitespace-delimited word.
    target_words = max(1, int(round(target_tokens / 1.3)))
    repeated = []
    while len(repeated) < target_words:
        repeated.extend(words)
    return ' '.join(repeated[:target_words])


def _tokenize_prompt(base_url, seed_text, prompt_tokens, timeout):
    """Obtain at least prompt_tokens exact token IDs from llama.cpp /tokenize."""
    multiplier = max(32, int(math.ceil(prompt_tokens / max(1, len(seed_text.split())) * 2)))
    for _ in range(4):
        with _post(base_url, '/tokenize', {'content': (seed_text + '\n') * multiplier, 'add_special': True}, timeout) as response:
            tokens = json.load(response).get('tokens')
        if (not isinstance(tokens, list)
                or any(not isinstance(token, int) or isinstance(token, bool) for token in tokens)):
            raise ValueError(f'The engine must provide at least {prompt_tokens} integer token IDs through /tokenize')
        if len(tokens) >= prompt_tokens:
            return tokens[:prompt_tokens]
        multiplier *= 2
    raise ValueError(f'The engine must provide at least {prompt_tokens} integer token IDs through /tokenize')


def performance(
    base_url,
    model,
    filler,
    repeats=3,
    timeout=7200,
    output='performance.json',
    *,
    prompt_tokens=512,
    max_tokens=32,
    seed=1234,
    prompt_mode='llama_tokenize',
    allow_missing_timings=False,
    prompt_token_tolerance=0,
    llama_extras=True,
):
    """Measure performance requests; warm-up is a separate job."""
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError('repeats must be positive')
    if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int) or prompt_tokens < 1:
        raise ValueError('prompt_tokens must be positive')
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise ValueError('max_tokens must be positive')
    if isinstance(prompt_token_tolerance, bool) or not isinstance(prompt_token_tolerance, int) or prompt_token_tolerance < 0:
        raise ValueError('prompt_token_tolerance must be non-negative')
    if prompt_mode not in {'llama_tokenize', 'text', 'auto'}:
        raise ValueError(f'Unsupported prompt_mode: {prompt_mode!r}')
    seed = _parse_optional_seed(seed)

    seed_text = Path(filler).read_text(encoding='utf-8').strip()
    if not seed_text:
        raise ValueError('The pinned filler is empty')

    used_token_ids = False
    mode_used = prompt_mode
    if prompt_mode == 'text':
        prompt_payload = _build_text_prompt(seed_text, prompt_tokens)
    elif prompt_mode == 'llama_tokenize':
        # Include the model's BOS once, then pass the exact IDs back to its tokenizer.
        # https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
        prompt_payload = _tokenize_prompt(base_url, seed_text, prompt_tokens, timeout)
        used_token_ids = True
    else:  # 'auto'
        try:
            prompt_payload = _tokenize_prompt(base_url, seed_text, prompt_tokens, timeout)
            used_token_ids = True
            mode_used = 'llama_tokenize'
        except (urllib.error.HTTPError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in {400, 404, 405, 501}:
                raise
            prompt_payload = _build_text_prompt(seed_text, prompt_tokens)
            used_token_ids = False
            mode_used = 'text_fallback'

    records = []
    scope = f'{prompt_tokens} input / {max_tokens} output tokens; no in-window warm-up ({mode_used})'
    for _ in range(repeats):
        body = {
            'model': model,
            'prompt': prompt_payload,
            'max_tokens': max_tokens,
            'stream': True,
            'stream_options': {'include_usage': True},
            'temperature': 0,
        }
        if seed is not None:
            body['seed'] = seed
        if llama_extras:
            body['cache_prompt'] = False
            body['ignore_eos'] = True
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
        _write(output, {'scope': scope, 'prompt_mode': mode_used, 'requests': records})
        obs_prompt = usage.get('prompt_tokens') if isinstance(usage, dict) else None
        obs_comp = usage.get('completion_tokens') if isinstance(usage, dict) else None
        if not done or not _number(obs_prompt) or obs_prompt <= 0 or not _number(obs_comp) or obs_comp <= 0:
            raise ValueError('Performance request lacks a completed stream or valid usage counts')
        if used_token_ids:
            if abs(obs_prompt - prompt_tokens) > prompt_token_tolerance:
                raise ValueError(
                    f'Performance prompt_tokens={obs_prompt} differs from expected {prompt_tokens} '
                    f'(tolerance={prompt_token_tolerance})'
                )
        elif prompt_token_tolerance > 0 and abs(obs_prompt - prompt_tokens) > prompt_token_tolerance:
            raise ValueError(
                f'Performance prompt_tokens={obs_prompt} differs from target {prompt_tokens} '
                f'(tolerance={prompt_token_tolerance})'
            )
        if llama_extras and obs_comp != max_tokens:
            raise ValueError(f'Performance completion_tokens={obs_comp} differs from expected {max_tokens}')
        if not llama_extras and obs_comp > max_tokens:
            raise ValueError(f'Performance completion_tokens={obs_comp} exceeds max_tokens={max_tokens}')
        if isinstance(timings, dict) and timings:
            if (timings.get('prompt_n') != obs_prompt or timings.get('predicted_n') != obs_comp
                    or not _number(timings.get('predicted_ms')) or timings['predicted_ms'] <= 0):
                raise ValueError('Performance request has inconsistent or invalid engine timings')
        elif not allow_missing_timings:
            raise ValueError(
                f'Performance request lacks engine timings (expected {prompt_tokens}/{max_tokens}); '
                'pass --allow-missing-timings for standard OpenAI-compatible engines'
            )
    return records


def ruler_score(prediction, references):
    """The archived RULER scorer on one prediction and its reference strings."""
    cleaned = re.sub(r'[\x00-\x1f]', '\n', prediction.strip()).strip().lower()
    return sum(reference.lower() in cleaned for reference in references) / len(references)


def ruler(
    base_url,
    model,
    inputs,
    timeout=7200,
    *,
    max_tokens=128,
    min_input_tokens=1800,
    max_input_tokens=2306,
    allow_truncation=False,
    tasks=('niah_single_2', 'ruler_qa_hotpot'),
    stop=('\nQuestion:',),
    seed=1234,
    llama_extras=True,
):
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise ValueError('max_tokens must be positive')
    if min_input_tokens is not None and (isinstance(min_input_tokens, bool) or not isinstance(min_input_tokens, int) or min_input_tokens < 0):
        raise ValueError('min_input_tokens must be a non-negative integer or None')
    if max_input_tokens is not None and (isinstance(max_input_tokens, bool) or not isinstance(max_input_tokens, int) or max_input_tokens < 0):
        raise ValueError('max_input_tokens must be a non-negative integer or None')
    if min_input_tokens == 0:
        min_input_tokens = None
    if max_input_tokens == 0:
        max_input_tokens = None
    if min_input_tokens is not None and max_input_tokens is not None and min_input_tokens > max_input_tokens:
        raise ValueError('min_input_tokens cannot exceed max_input_tokens')
    seed = _parse_optional_seed(seed)

    rows = [json.loads(line) for line in Path(inputs).read_text(encoding='utf-8').splitlines() if line.strip()]
    if not rows:
        raise ValueError('RULER inputs file is empty')
    row_tasks = [row.get('task') for row in rows]
    if any(not isinstance(t, str) or not t for t in row_tasks) or len(set(row_tasks)) != len(row_tasks):
        raise ValueError('Each RULER input row must have a unique nonempty task name')
    if tasks is not None:
        expected_tasks = set(tasks)
        if len(rows) != len(expected_tasks) or set(row_tasks) != expected_tasks:
            raise ValueError(
                'Compact RULER requires exactly the configured tasks: ' + ', '.join(sorted(expected_tasks))
            )

    stop_list = list(stop) if stop else None
    raw, results = [], {}
    for row in rows:
        if (not isinstance(row.get('prompt'), str) or not row['prompt']
                or not isinstance(row.get('references'), list) or not row['references']
                or any(not isinstance(ref, str) or not ref for ref in row['references'])):
            raise ValueError('Each RULER input needs a prompt and nonempty reference strings')
        body = {
            'model': model,
            'prompt': row['prompt'],
            'max_tokens': max_tokens,
            'temperature': 0,
        }
        if seed is not None:
            body['seed'] = seed
        if llama_extras:
            body['cache_prompt'] = False
        if stop_list:
            body['stop'] = stop_list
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
        if (not _number(actual) or actual <= 0
                or (min_input_tokens is not None and actual < min_input_tokens)
                or (max_input_tokens is not None and actual > max_input_tokens)
                or not isinstance(prediction, str) or not choice.get('finish_reason')
                or (truncated and not allow_truncation)):
            bounds = f'{min_input_tokens or 1}..{max_input_tokens or "inf"}'
            raise ValueError(
                f'RULER request failed validation (observed input_tokens={actual}, expected {bounds}, '
                f'finish_reason={choice.get("finish_reason")!r}, allow_truncation={allow_truncation})'
            )
        results[row['task']] = {
            'selected_sample_match': ruler_score(prediction, row['references']),
            'actual_input_tokens': actual,
            'truncated': int(truncated),
        }
    document = {
        'results': results,
        'scope': f'{len(results)} compact RULER request(s) (max_tokens={max_tokens}); not full-suite accuracy',
    }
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
        sub.add_argument('--seed', default='1234', help='Integer seed, or "none" to omit seed')
        sub.add_argument('--no-llama-extras', action='store_true',
                         help='Omit llama.cpp-specific fields (cache_prompt, ignore_eos) for strict OpenAI engines')
        if name == 'performance':
            sub.add_argument('--filler', required=True, type=Path)
            sub.add_argument('--repeats', type=int, default=3)
            sub.add_argument('--prompt-tokens', type=int, default=512)
            sub.add_argument('--max-tokens', type=int, default=32)
            sub.add_argument('--prompt-mode', choices=('llama_tokenize', 'text', 'auto'), default='llama_tokenize')
            sub.add_argument('--allow-missing-timings', action='store_true',
                             help='Accept OpenAI-compatible responses without llama.cpp timings')
            sub.add_argument('--prompt-token-tolerance', type=int, default=0)
            sub.add_argument('--output', default='performance.json', type=Path)
        else:
            sub.add_argument('--inputs', required=True, type=Path)
            sub.add_argument('--max-tokens', type=int, default=128)
            sub.add_argument('--min-input-tokens', type=int, default=1800,
                             help='Minimum observed prompt_tokens (0 disables lower bound)')
            sub.add_argument('--max-input-tokens', type=int, default=2306,
                             help='Maximum observed prompt_tokens (0 disables upper bound)')
            sub.add_argument('--allow-truncation', action='store_true',
                             help='Allow finish_reason=="length" without raising')
            sub.add_argument('--tasks', default='niah_single_2,ruler_qa_hotpot',
                             help='Comma-separated expected task names, or "any" to accept any unique tasks in inputs')
            sub.add_argument('--stop', action='append', default=None,
                             help='Stop sequence (repeatable; defaults to "\\nQuestion:")')
            sub.add_argument('--no-stop', action='store_true', help='Do not send any stop sequences')
    args = parser.parse_args(argv)
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error('--timeout must be positive and finite')
    try:
        seed = _parse_optional_seed(args.seed)
    except ValueError as exc:
        parser.error(str(exc))
    if args.workload == 'performance':
        performance(
            args.base_url,
            args.model,
            args.filler,
            args.repeats,
            args.timeout,
            args.output,
            prompt_tokens=args.prompt_tokens,
            max_tokens=args.max_tokens,
            seed=seed,
            prompt_mode=args.prompt_mode,
            allow_missing_timings=args.allow_missing_timings,
            prompt_token_tolerance=args.prompt_token_tolerance,
            llama_extras=not args.no_llama_extras,
        )
    else:
        if args.tasks.strip().lower() in {'any', '*', ''}:
            tasks = None
        else:
            tasks = tuple(part.strip() for part in args.tasks.split(',') if part.strip())
        if args.no_stop:
            stop = None
        elif args.stop is not None:
            stop = tuple(args.stop)
        else:
            stop = ('\nQuestion:',)
        ruler(
            args.base_url,
            args.model,
            args.inputs,
            args.timeout,
            max_tokens=args.max_tokens,
            min_input_tokens=args.min_input_tokens,
            max_input_tokens=args.max_input_tokens,
            allow_truncation=args.allow_truncation,
            tasks=tasks,
            stop=stop,
            seed=seed,
            llama_extras=not args.no_llama_extras,
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
