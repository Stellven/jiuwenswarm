"""Unit tests for FACTORY_SCHEDULER_TURN_TIMEOUT_S configuration."""
from __future__ import annotations

from jiuwenswarm.factory import scheduler_agent


def test_turn_seconds_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv('FACTORY_SCHEDULER_TURN_TIMEOUT_S', raising=False)
    turn_s, proc_s = scheduler_agent.turn_seconds()
    assert turn_s == 900.0
    assert proc_s == 960.0

    monkeypatch.setenv('FACTORY_SCHEDULER_TURN_TIMEOUT_S', '1800')
    turn_s, proc_s = scheduler_agent.turn_seconds()
    assert turn_s == 1800.0
    assert proc_s == 1860.0

    # Still bounded by run budget_s
    turn_s, proc_s = scheduler_agent.turn_seconds(budget_s=600)
    assert turn_s == 540.0
    assert proc_s == 600.0

    # Invalid / extreme values clamp safely
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN_TIMEOUT_S', 'not-a-number')
    assert scheduler_agent.turn_seconds()[0] == 900.0
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN_TIMEOUT_S', '99999')
    assert scheduler_agent.turn_seconds()[0] == 7200.0
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN_TIMEOUT_S', '10')
    assert scheduler_agent.turn_seconds()[0] == 60.0
