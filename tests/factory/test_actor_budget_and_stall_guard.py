"""Regression tests for actor iteration budgets, wrap-up nudges, and transient E2E poll retries."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import agent_runtime, deep_agent_runtime


def test_actor_budget_defaults_give_headroom_for_inspect_engine():
    assert agent_runtime.ACTOR_ITERATIONS >= 64
    assert deep_agent_runtime.ACTOR_HARD_BUDGET >= 64
    assert deep_agent_runtime.ACTOR_SOFT_BUDGET <= deep_agent_runtime.ACTOR_HARD_BUDGET - 6


def test_wrap_up_rail_injects_soft_and_critical_nudges():
    rail = deep_agent_runtime.FactoryDecisionWrapUpRail(role='actor', soft_budget=10)
    messages: list[dict[str, str]] = []
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=messages))

    async def run():
        for _ in range(13):
            await rail.before_model_call(ctx)

    asyncio.run(run())
    assert rail.wrap_up_injected is True
    assert rail.final_nudge_injected is True
    assert len(messages) == 2
    assert 'soft-budget' in messages[0]['content']
    assert 'CRITICAL' in messages[1]['content']


def test_terminal_poll_retries_transient_econnreset(monkeypatch):
    import sys
    from pathlib import Path

    tests_factory = str(Path(__file__).resolve().parent)
    if tests_factory not in sys.path:
        sys.path.insert(0, tests_factory)
    import test_unattended_frontend_e2e_gate as gate

    monkeypatch.setattr(gate, 'sleep', lambda _s: None)
    calls = {'n': 0}

    class FakeResp:
        ok = True
        status = 200

        def json(self):
            return {'campaigns': [{'campaign_id': 'crun-test', 'status': 'completed'}]}

    class FakeRequest:
        def get(self, _url, timeout=30_000):
            calls['n'] += 1
            if calls['n'] < 3:
                raise ConnectionResetError('read ECONNRESET')
            return FakeResp()

    row = gate._terminal(SimpleNamespace(request=FakeRequest()), 'crun-test', timeout=60)
    assert row['status'] == 'completed'
    assert calls['n'] == 3
