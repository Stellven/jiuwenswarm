#!/usr/bin/env python3
"""Reusable Playwright E2E & continuous hillclimb automation CLI for Software Factory Cockpit.

Drives the real Cockpit UI (zero bypass) with natural operator intents for Granite-4.0-H-Tiny
and LiquidAI LFM2.5-24B-A2B on Bluezone SM89 and DGX Spark GB10, captures before/after
screenshots, polls to terminal status, and verifies lab-report.json SHA-256 readback.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep

DEFAULT_ORIGIN = 'http://100.95.174.50:19210'
RUNS_PATH = '/api/factory/cockpit/continuous-runs'

NATURAL_PROMPTS = {
    ('granite-4.0-h-tiny', 'bluezone-sm89'): (
        'Optimize steady-state greedy decode throughput for Granite-4.0-H-Tiny on Bluezone SM89. '
        'Keep Q4_K_M weights and F16 KV caches unchanged and preserve exact greedy parity.'
    ),
    ('lfm2.5-24b-a2b', 'bluezone-sm89'): (
        'Maximize steady-state greedy decode throughput for LFM2.5-24B-A2B on Bluezone SM89 '
        '(RTX 4080 SUPER). Keep Q4_K_M weights and F16 KV caches unchanged, preserve exact greedy '
        'parity and per-GPU VRAM limits, and use profiling and prior wave results to select the '
        'highest-impact kernel and runtime combinations.'
    ),
    ('lfm2.5-24b-a2b', 'spark-gb10'): (
        'Maximize steady-state greedy decode throughput for LFM2.5-24B-A2B on DGX Spark GB10 '
        '(128 GB unified memory). Keep Q4_K_M weights and F16 KV caches unchanged, preserve exact '
        'greedy parity, and use profiling and prior wave results to select the highest-impact '
        'MoE, kernel, and runtime combinations.'
    ),
}


def resolve_prompt(model: str, target: str, explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    key = (model.strip().lower(), target.strip().lower())
    if key in NATURAL_PROMPTS:
        return NATURAL_PROMPTS[key]
    return (
        f'Optimize steady-state greedy decode throughput for {model} on {target}. '
        'Preserve exact greedy parity, memory limits, and use profiling plus prior wave receipts '
        'to select the highest-impact kernel and runtime combinations.'
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', default=os.getenv('COCKPIT_ORIGIN', DEFAULT_ORIGIN))
    parser.add_argument('--target', default='bluezone-sm89', choices=['bluezone-sm89', 'spark-gb10'])
    parser.add_argument('--model', default='granite-4.0-h-tiny')
    parser.add_argument('--shape', default='2x1x1', choices=['2x1x1', '4x1x4'])
    parser.add_argument('--prompt', default=None, help='Override natural operator intent prompt.')
    parser.add_argument('--timeout', type=int, default=7200)
    parser.add_argument('--screenshot-dir', type=Path, default=None)
    parser.add_argument('--dry-run', action='store_true', help='Print resolved submission plan and exit.')
    return parser


def _resolve_token() -> str:
    token = os.getenv('COCKPIT_OPERATOR_TOKEN', '').strip()
    if not token and (token_file := os.getenv('COCKPIT_OPERATOR_TOKEN_FILE', '').strip()):
        token = Path(token_file).read_text(encoding='utf-8').strip()
    return token


def _poll_terminal(context, origin: str, campaign_id: str, timeout_s: int) -> dict:
    deadline = monotonic() + timeout_s
    transient = 0
    while monotonic() < deadline:
        try:
            res = context.request.get(origin + RUNS_PATH, timeout=30_000)
            transient = 0
        except Exception:
            transient += 1
            if transient >= 5:
                raise
            sleep(5)
            continue
        if not res.ok:
            raise RuntimeError(f'Cockpit readback failed with HTTP {res.status}')
        row = next((c for c in res.json().get('campaigns', []) if c.get('campaign_id') == campaign_id), None)
        if row and row.get('status') not in {'running', 'stopping_after_current'}:
            return row
        sleep(5)
    raise TimeoutError(f'Campaign {campaign_id} did not settle within {timeout_s}s')


def run_live(args: argparse.Namespace) -> dict:
    from playwright.sync_api import sync_playwright

    intent_text = resolve_prompt(args.model, args.target, args.prompt)
    plan = {
        'origin': args.origin,
        'target': args.target,
        'model': args.model,
        'shape': args.shape,
        'prompt': intent_text,
        'dry_run': args.dry_run,
    }
    if args.dry_run:
        return plan

    token = _resolve_token()
    if not token:
        raise RuntimeError('Set COCKPIT_OPERATOR_TOKEN or COCKPIT_OPERATOR_TOKEN_FILE')

    if args.screenshot_dir:
        args.screenshot_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw, pw.chromium.launch() as browser:
        context = browser.new_context(
            viewport={'width': 1440, 'height': 900},
            http_credentials={'username': 'operator', 'password': token, 'origin': args.origin},
        )
        page = context.new_page()
        page.goto(args.origin, wait_until='networkidle', timeout=60_000)
        page.get_by_test_id('wave-intake-profile').select_option(args.target)
        page.get_by_test_id('factory-runs-wave-intake-prompt').fill(intent_text)
        page.get_by_test_id('factory-runs-fresh-bluezone-shape').select_option(args.shape)
        if args.screenshot_dir:
            page.screenshot(path=str(args.screenshot_dir / '01-before-submit.png'), full_page=True)

        with page.expect_response(
            lambda r: r.request.method == 'POST' and r.url.startswith(args.origin + RUNS_PATH),
            timeout=120_000,
        ) as resp_info:
            page.get_by_test_id('factory-runs-fresh-bluezone-submit').click()
        resp = resp_info.value
        if not resp.ok:
            raise RuntimeError(f'Submission failed ({resp.status}): {resp.text()}')
        campaign_id = resp.json()['campaign_id']

        row = _poll_terminal(context, args.origin, campaign_id, args.timeout)
        wave_id = row.get('wave_id') or f'gui-wave-{campaign_id}-iter1'
        report_sha = None
        if row.get('status') == 'completed':
            rep = context.request.get(f'{args.origin}/api/factory/cockpit/waves/{wave_id}/artifact/lab-report.json')
            if rep.ok:
                report_sha = sha256(rep.body()).hexdigest()
        page.goto(args.origin, wait_until='networkidle', timeout=60_000)
        if args.screenshot_dir:
            page.screenshot(path=str(args.screenshot_dir / '02-after-terminal.png'), full_page=True)

        return {
            **plan,
            'campaign_id': campaign_id,
            'wave_id': wave_id,
            'status': row.get('status'),
            'error': row.get('error'),
            'best_tok_s': row.get('best_tok_s'),
            'report_sha256': report_sha,
        }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_live(args)
    print(json.dumps(result, indent=2))
    return 0 if args.dry_run or result.get('status') == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
