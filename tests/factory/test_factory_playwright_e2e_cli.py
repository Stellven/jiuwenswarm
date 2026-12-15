"""Unit tests for the reusable Playwright E2E automation CLI (scripts/factory_playwright_e2e.py)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_cli():
    path = Path(__file__).resolve().parents[2] / 'scripts' / 'factory_playwright_e2e.py'
    spec = importlib.util.spec_from_file_location('factory_playwright_e2e', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_resolve_prompt_natural_defaults_for_granite_and_lfm25():
    cli = _load_cli()
    g = cli.resolve_prompt('granite-4.0-h-tiny', 'bluezone-sm89')
    assert 'Granite-4.0-H-Tiny' in g and 'Q4_K_M' in g and 'greedy parity' in g

    lfm_bz = cli.resolve_prompt('lfm2.5-24b-a2b', 'bluezone-sm89')
    assert 'LFM2.5-24B-A2B' in lfm_bz and 'RTX 4080 SUPER' in lfm_bz

    lfm_sp = cli.resolve_prompt('lfm2.5-24b-a2b', 'spark-gb10')
    assert 'LFM2.5-24B-A2B' in lfm_sp and 'DGX Spark GB10' in lfm_sp


def test_cli_dry_run_outputs_clean_json(capsys):
    cli = _load_cli()
    rc = cli.main(['--target', 'spark-gb10', '--model', 'lfm2.5-24b-a2b', '--shape', '4x1x4', '--dry-run'])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out['dry_run'] is True
    assert out['target'] == 'spark-gb10'
    assert out['model'] == 'lfm2.5-24b-a2b'
    assert out['shape'] == '4x1x4'
    assert 'LFM2.5-24B-A2B' in out['prompt']
