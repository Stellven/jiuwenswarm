from tests.factory.test_checkpoint_reader_viability import CAPSULES, replay


def test_prefix_state_cache_viability(tmp_path):
    replay(tmp_path, "prefix_state_cache", ['allocation_fallback', 'host_budget_source', 'host_budget_limits', 'failure_invalidation', 'save_publication'])


def test_failed_restore_discards_retained_entries():
    from jiuwenswarm.factory.ccs.prefix_state_cache.helpers.replay_prefix import PrefixCache
    cache = PrefixCache(1000, 4)
    cache.save([1, 2], "adapter-A")
    cache.save([3, 4], "adapter-B")
    cache.invalidate()
    assert cache.load([1, 2], "adapter-B") == 0
    assert not cache.save([9], "adapter-B")
    assert cache.stats()["hits"] == 0
    assert cache.stats()["misses"] == 0
    assert cache.bytes() == 0


def test_replay_counts_only_final_resumed_prefix():
    from jiuwenswarm.factory.ccs.prefix_state_cache.helpers.replay_prefix import PrefixCache
    cache = PrefixCache(1000, 4)
    cache.save([1, 2, 3, 4])
    assert cache.load([1, 2, 3, 4], resumed=2) == 2
    assert cache.load([1, 2, 3, 4], resumed=3) == 3
    assert cache.stats()["tokens_reused"] == 5


def test_zero_usable_tokens_need_not_corrupt_the_snapshot():
    from jiuwenswarm.factory.ccs.prefix_state_cache.helpers.replay_prefix import PrefixCache
    cache = PrefixCache(1000, 4)
    cache.save([7, 8])
    assert cache.load([7, 8], resumed=0) == 0
    assert cache.load([7, 8], resumed=1) == 1


def test_zero_grant_is_disabled_and_negative_input_is_rejected():
    import pytest
    from jiuwenswarm.factory.ccs.prefix_state_cache.helpers.replay_prefix import PrefixCache
    cache = PrefixCache(0, 4)
    assert not cache.save([1, 2])
    assert cache.bytes() == 0
    assert cache.stats()["saves"] == 0
    with pytest.raises(ValueError):
        PrefixCache(-1, 4)
