"""Exercise the offline drill with its persisted budget and evolving release contents."""
import json

from scripts.factory import demos


def test_repair_uses_one_running_budget_for_both_scheduler_turns(tmp_path):
    demos.drill_repair.run_drill(tmp_path)
    state = json.loads((tmp_path / 'factory/sessions/drill.state.json').read_bytes())
    assert state['started'] <= state['tick']
    assert state['active_s'] > 0
    assert state['turns'] == 0  # The drill runs scheduler turns only.


def test_resend_accounts_for_a_changed_workload_on_each_release(tmp_path, monkeypatch):
    seal = demos.LabManager.release
    workload = tmp_path / 'workload.txt'
    generations = iter(['first', 'again', 'metadata', 'resume'])

    def release_with_workload(manager, *args, **kwargs):
        workload.write_text(next(generations))
        return seal(manager, *args, workload=[workload], **kwargs)

    monkeypatch.setattr(demos.LabManager, 'release', release_with_workload)
    demos.pack_resend(tmp_path)
