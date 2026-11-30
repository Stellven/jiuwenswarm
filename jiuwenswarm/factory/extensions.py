"""Extension seam: run-specific modules add checks to the generic factory without the core importing them.

The core never names an extension module. A module registers hooks when it is imported; the core asks for the
hooks that apply to one task and calls them at fixed points. A hook applies when its key is present in the
mapping the core passes: a task's ``constraints`` (for example ``seeding_checkpoint``), or a contract's
``extensions`` (for example ``muse.r11-seeding``). Capped-run recipes register by recipe name.

Modules are activated by import, from either source:

    FACTORY_EXTENSIONS=jiuwenswarm.factory.demo.muse_r11_gate,...      (operator environment)
    task constraints: {"extension_modules": ["jiuwenswarm.factory.demo.muse_r11_gate"]}

Only modules inside the ``jiuwenswarm`` package are imported. A listed module that cannot be imported fails the
call that needed it (fail closed), so a task that depends on an extension never runs as if it had none.

Hook points (``point``: signature):

    decision        fn(host, task, config, record)                       raise to refuse a terminal decision
    build_request   fn(host, task, config, request, node_id)             raise to refuse a build request
    controller_wait fn(host, task, config) -> None | (reason, deadline_reached)
    node_guard      fn(host, task_id, config, nodes, node_id)            raise ValueError to hold dispatch
    lab_draft       fn(task, config, contract, draft) -> draft           adjust a drafted lab task
    lab_compose     fn(host, task, config, node_id, lab_task)            raise to refuse a lab package
    lab_host_path   fn(contract, config, lab_task, path) -> bool         True allows one absolute path (contract key)
    check_inputs    fn(checks, host, task, config, node, entry, checkout, diff_path, verifier_inputs, refs)
                        -> NOT_HANDLED | verifier_inputs                 host-bound verifier inputs for node_check.start
    verifier_call   fn(host, task, config, request)                      re-check inputs before a capsule verifier runs
    host_check      fn(store, task, config, node, entry, refs) -> NOT_HANDLED | found
    host_artifacts  fn(store, task, config, entry, refs) -> list         extra artifacts for a passing host check
    source_guard    fn(host, task, config, operation, inputs)            raise to refuse a source_workbench
                        write/edit/localcommit (the caller lives in source_workbench.py)
"""
from __future__ import annotations

import importlib
import os

NOT_HANDLED = object()
ENV = 'FACTORY_EXTENSIONS'
POINTS = frozenset({'decision', 'build_request', 'controller_wait', 'node_guard', 'lab_draft', 'lab_compose',
                    'lab_host_path', 'check_inputs', 'verifier_call', 'host_check', 'host_artifacts', 'source_guard'})

_hooks: dict[str, dict[str, object]] = {point: {} for point in POINTS}
_recipes: dict[str, dict] = {}
_contract_dirs: list = []


def register(point, key, fn):
    """Register ``fn`` at ``point`` for tasks (or contracts) that carry ``key``."""
    if point not in POINTS:
        raise ValueError(f'Unknown extension point {point!r}')
    _hooks[point][key] = fn
    return fn


def register_capped_recipe(name, admit, execute, *, model_load=True):
    """A capped-run recipe: ``admit(host, task_id, args, node_id) -> request`` and ``execute(run) -> result``."""
    _recipes[name] = dict(admit=admit, execute=execute, model_load=model_load)


def register_contract_dir(path):
    """An extra directory of checked-in contracts, searched after the core contracts."""
    if path not in _contract_dirs:
        _contract_dirs.append(path)


def contract_dirs():
    load()
    return list(_contract_dirs)


def _import(names):
    for name in names:
        name = name.strip()
        if not name:
            continue
        if not (name == 'jiuwenswarm' or name.startswith('jiuwenswarm.')):
            raise ValueError(f'Extension module {name!r} is outside the jiuwenswarm package')
        importlib.import_module(name)


def load(task=None):
    """Import the extension modules named by the environment and by ``task``."""
    _import(os.environ.get(ENV, '').split(','))
    if task:
        listed = (task.get('constraints') or {}).get('extension_modules') or []
        if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
            raise ValueError('constraints.extension_modules lists module names')
        _import(listed)


def hooks(point, mapping, task=None):
    """The (fn, config) pairs registered at ``point`` whose key is present in ``mapping``."""
    load(task)
    if not mapping:
        return []
    return [(fn, mapping[key]) for key, fn in _hooks[point].items() if key in mapping]


def task_hooks(point, task):
    return hooks(point, task.get('constraints') or {}, task)


def recipe(name, task=None):
    load(task)
    return _recipes.get(name)


def recipes():
    load()
    return dict(_recipes)
