import pytest

from jiuwenswarm.factory import fresh_bluezone


def _sample_inputs() -> dict:
    return {'seed': {'commit': 'a' * 40}}


def _sample_handoff() -> dict:
    return {
        'dimension_shape': {'C': 2, 'D': 1, 'R': 1},
        'fresh_inputs': _sample_inputs(),
        'requested_cells': [[1, 1, 1], [2, 1, 1]],
        'gpu_ids': ['GPU-0', 'GPU-1'],
        'deliveries': [
            {'combo_id': 'w-1', 'cell': [1, 1, 1], 'source': {'base_commit': 'a' * 40, 'head_tree': '1' * 40}},
            {'combo_id': 'w-2', 'cell': [2, 1, 1], 'source': {'base_commit': 'a' * 40, 'head_tree': '2' * 40}},
        ],
    }


def _measured_row(row_id: str, cell, *, role: str | None = None) -> dict:
    row = {
        'id': row_id,
        'quant': 'Q4_K_M',
        'stage1_ok': True,
        'parity': True,
        'gpu_results': {
            'tier1': [{'gpu': 'GPU-0', 'parity': True}, {'gpu': 'GPU-1', 'parity': True}],
            'tier2': [{'gpu': 'GPU-0', 'parity': True}, {'gpu': 'GPU-1', 'parity': True}],
        },
    }
    if role:
        row['role'] = role
    else:
        row['cell'] = cell
    return row


def test_verify_matrix_accepts_measured_winner_with_build_failed_sibling():
    board = {
        'results': [
            _measured_row('stock-q4-k-m', None, role='baseline'),
            _measured_row('w-1', [1, 1, 1]),
            {'id': 'w-2', 'cell': [2, 1, 1], 'quant': 'Q4_K_M', 'status': 'build_failed', 'stage1_ok': False, 'parity': False},
        ]
    }
    fresh_bluezone.verify_matrix(_sample_handoff(), board, _sample_inputs())


def test_verify_matrix_rejects_wave_when_all_candidates_build_failed():
    board = {
        'results': [
            _measured_row('stock-q4-k-m', None, role='baseline'),
            {'id': 'w-1', 'cell': [1, 1, 1], 'quant': 'Q4_K_M', 'status': 'build_failed', 'stage1_ok': False, 'parity': False},
            {'id': 'w-2', 'cell': [2, 1, 1], 'quant': 'Q4_K_M', 'status': 'build_failed', 'stage1_ok': False, 'parity': False},
        ]
    }
    with pytest.raises(ValueError, match='lacks paired measurements'):
        fresh_bluezone.verify_matrix(_sample_handoff(), board, _sample_inputs())
