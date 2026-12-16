from pathlib import Path

from jiuwenswarm.factory import ai_planner, parallel, scheduler_handoff


def _sample_task_input(max_deliveries: int) -> dict:
    return {
        'input_id': 'test-worktrees-task',
        'objective': 'Improve Granite CUDA decode throughput.',
        'subject': {
            'engine': {
                'name': 'llama.cpp.git',
                'repository': 'https://example.invalid/llama.cpp.git',
                'revision': 'a' * 40,
            }
        },
        'target': {'profile': 'bluezone-sm89'},
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
            'budget': {'max_steps': 24},
            'delivery': {
                'mode': 'source_only',
                'min_deliveries': max_deliveries,
                'max_deliveries': max_deliveries,
                'distinct': True,
            },
        },
    }


def _sample_compiled() -> dict:
    return {
        'node_contracts': {
            'nodes': [
                {'node_id': 'inspect_engine', 'kind': 'inspect', 'ccs': [{'cc': 'factory.engine_inspector'}]},
                {'node_id': 'integrate_c1', 'kind': 'integrate', 'ccs': [{'cc': 'factory.source_workbench'}]},
                {'node_id': 'integrate_c2', 'kind': 'integrate', 'ccs': [{'cc': 'factory.source_workbench'}]},
            ]
        }
    }


def test_task_bundle_enables_worktrees_for_multi_candidate_disjoint_checkouts(tmp_path: Path):
    model = {
        'max_parallel': 4,
        'exclusive': {
            'inspect_engine': [],
            'integrate_c1': ['checkout:candidate_c1_d1_r1'],
            'integrate_c2': ['checkout:candidate_c2_d1_r1'],
            'deliver_c1': [],
            'deliver_c2': [],
        },
    }
    task = ai_planner._task_bundle(
        _sample_task_input(max_deliveries=2),
        _sample_compiled(),
        tmp_path / 'contract.json',
        tmp_path / 'plan.json',
        execution_model=model,
    )
    assert task['constraints']['parallel']['worktrees'] is True
    assert task['constraints']['parallel']['max_nodes'] == 2
    assert parallel.settings(task) == (2, None, True)
    assert scheduler_handoff.parallel_problems(task, model) == []


def test_task_bundle_keeps_serial_single_delivery_unchanged(tmp_path: Path):
    model = {
        'max_parallel': 4,
        'exclusive': {
            'inspect_engine': [],
            'integrate_c1': ['checkout:candidate_c1_d1_r1'],
            'deliver_c1': [],
        },
    }
    task = ai_planner._task_bundle(
        _sample_task_input(max_deliveries=1),
        _sample_compiled(),
        tmp_path / 'contract.json',
        tmp_path / 'plan.json',
        execution_model=model,
    )
    assert 'worktrees' not in task['constraints']['parallel']
    assert 'max_nodes' not in task['constraints']['parallel']
    assert parallel.settings(task) == (1, None, False)
    assert scheduler_handoff.parallel_problems(task, model) == []


def test_task_bundle_respects_max_parallel_one(tmp_path: Path):
    model = {
        'max_parallel': 1,
        'exclusive': {
            'integrate_c1': ['checkout:candidate_c1_d1_r1'],
            'integrate_c2': ['checkout:candidate_c2_d1_r1'],
        },
    }
    task = ai_planner._task_bundle(
        _sample_task_input(max_deliveries=2),
        _sample_compiled(),
        tmp_path / 'contract.json',
        tmp_path / 'plan.json',
        execution_model=model,
    )
    assert parallel.settings(task) == (1, None, False)
    assert scheduler_handoff.parallel_problems(task, model) == []
