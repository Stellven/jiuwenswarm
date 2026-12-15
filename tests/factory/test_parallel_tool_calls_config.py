"""Tests for DeepAgent parallel_tool_calls and timeout defaults."""
from __future__ import annotations

import pytest

pytest.importorskip('openjiuwen')

from jiuwenswarm.factory import deep_agent_runtime as dar


def test_parallel_tool_calls_defaults_true_and_honors_env(monkeypatch):
    monkeypatch.delenv('FACTORY_PARALLEL_TOOL_CALLS', raising=False)
    assert dar._env_bool('FACTORY_PARALLEL_TOOL_CALLS', default=True) is True

    monkeypatch.setenv('FACTORY_PARALLEL_TOOL_CALLS', '0')
    assert dar._env_bool('FACTORY_PARALLEL_TOOL_CALLS', default=True) is False

    monkeypatch.setenv('FACTORY_PARALLEL_TOOL_CALLS', 'false')
    assert dar._env_bool('FACTORY_PARALLEL_TOOL_CALLS', default=True) is False

    monkeypatch.setenv('FACTORY_PARALLEL_TOOL_CALLS', '1')
    assert dar._env_bool('FACTORY_PARALLEL_TOOL_CALLS', default=True) is True


def test_build_factory_deep_agent_passes_parallel_tool_calls(monkeypatch):
    captured = {}

    def fake_create_deep_agent(model, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(dar, 'create_deep_agent', fake_create_deep_agent)
    monkeypatch.setattr(dar, 'build_openai_model', lambda *a, **kw: object())
    monkeypatch.delenv('FACTORY_PARALLEL_TOOL_CALLS', raising=False)

    dar.build_factory_deep_agent(
        role='actor',
        api_key='not-required',
        base_url='http://127.0.0.1:18768/v1',
        model_name='gpt-6.2-sol',
        system_prompt='test',
    )
    assert captured['parallel_tool_calls'] is True

    captured.clear()
    monkeypatch.setenv('FACTORY_PARALLEL_TOOL_CALLS', '0')
    dar.build_factory_deep_agent(
        role='actor',
        api_key='not-required',
        base_url='http://127.0.0.1:18768/v1',
        model_name='gpt-6.2-sol',
        system_prompt='test',
    )
    assert captured['parallel_tool_calls'] is False

    captured.clear()
    dar.build_factory_deep_agent(
        role='scheduler',
        api_key='not-required',
        base_url='http://127.0.0.1:18768/v1',
        model_name='gpt-6.2-sol',
        system_prompt='test',
        parallel_tool_calls=True,
    )
    assert captured['parallel_tool_calls'] is True
