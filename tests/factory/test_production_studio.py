import sys

import pytest
from fastapi import FastAPI

from jiuwenswarm.factory import planner_versions
from jiuwenswarm.gateway.channel_manager.web import production_studio as studio


@pytest.mark.skipif(sys.platform != 'linux', reason='systemd production Studio')
def test_production_start_requires_service_and_exclusive_process_lock(tmp_path, monkeypatch):
    config = dict(registry=str(tmp_path / 'registry'), socket=str(tmp_path / 'production.sock'))
    monkeypatch.setattr(studio, 'settings', lambda: config)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setattr(studio, '_in_service', lambda: False)
    with pytest.raises(RuntimeError, match='Use the production Studio'):
        studio.attach(FastAPI())
    monkeypatch.setattr(studio, '_in_service', lambda: True)
    monkeypatch.setattr(studio, 'admitted_version', lambda config: 'a' * 64)
    first = FastAPI()
    studio.attach(first)
    try:
        studio.attach(first)
        with pytest.raises(RuntimeError, match='Use the production Studio'):
            studio.attach(FastAPI())
    finally:
        first.state.production_studio_lock.close()
    replacement = FastAPI()
    studio.attach(replacement)
    replacement.state.production_studio_lock.close()


def test_production_reads_current_admission_and_refuses_fallback(tmp_path, monkeypatch):
    root = tmp_path / 'registry'
    config = dict(registry=str(root))
    planner_versions.initialize(root)
    monkeypatch.delenv('FACTORY_PLANNER_RELEASES', raising=False)
    with pytest.raises(ValueError, match='configured RSI planner registry'):
        studio.admitted_version(config)
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(root))
    with pytest.raises(ValueError, match='active RSI-admitted planner'):
        studio.admitted_version(config)
    first = planner_versions.activate(root, (0, 'builtin'), b'first', 'first')
    assert studio.admitted_version(config) == first[1]
    second = planner_versions.activate(root, first, b'second', 'second')
    assert studio.admitted_version(config) == second[1]
