from tests.factory.test_checkpoint_reader_viability import CAPSULES, replay


def test_quantized_matmul_kernel_viability(tmp_path):
    replay(tmp_path, "quantized_matmul_kernel", ['counter_lifetime'])


def test_every_generated_token_has_distinct_valid_ids():
    import pytest
    from jiuwenswarm.factory.ccs.quantized_matmul_kernel.helpers.switch_sweep import boundary_cases
    for experts, used in ((1, 1), (2, 2), (8, 2), (5, 4)):
        for case in boundary_cases(n_experts=experts, n_used=used):
            for row in case["assignment"]:
                assert len(set(row)) == len(row) == case["n_used"]
                assert all(0 <= expert < experts for expert in row)
    with pytest.raises(ValueError):
        boundary_cases(n_experts=1, n_used=2)


def test_stats_conserve_submissions_and_separate_no_change_from_idle():
    from jiuwenswarm.factory.ccs.quantized_matmul_kernel.helpers.check_stats import problems
    row = dict(calls=962, vector_path=686, tile_path=276, fallback_path=0, switch_changed=0)
    assert problems(row, "unchanged", None) == []
    assert problems(dict(row, calls=0, vector_path=0, tile_path=0), "unchanged", None)
    assert problems(dict(row, switch_changed=1), "unchanged", None)
    assert problems(dict(row, fallback_path=1), "any", None)
    assert problems(row, "idle", None)
