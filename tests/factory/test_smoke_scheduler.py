"""Runs scripts/factory/smoke_scheduler.py in process: every scenario must pass. Fake runners only; no model calls."""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/factory/smoke_scheduler.py'


def test_scheduler_smoke_passes(capsys):
    spec = importlib.util.spec_from_file_location('smoke_scheduler', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    code = module.main([])
    out = capsys.readouterr().out
    print(out)
    assert code == 0, out
    assert len(module.RESULTS) == 5 and all(ok for _, ok in module.RESULTS), out
