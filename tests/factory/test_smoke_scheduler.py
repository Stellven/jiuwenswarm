"""Runs scripts/factory/smoke_scheduler.py in process: every scenario must pass. Fake runners only; no model calls."""
import ast
from collections import Counter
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
    # Compare against the declarations so a scenario omitted from main also fails.
    declared = [decorator.args[0].value for fn in ast.parse(SCRIPT.read_text()).body
                if isinstance(fn, ast.FunctionDef) for decorator in fn.decorator_list
                if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name)
                and decorator.func.id == 'scenario']
    assert declared and Counter(module.RESULTS) == Counter((title, True) for title in declared), out
