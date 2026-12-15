"""Durable admission, dispatch ownership, and safe preflight retries."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from threading import Barrier

import pytest

from deploy.lab_agent.device_queue import DeviceQueue, QueueFull


def test_fifo_and_payload_identity_survive_restart_and_completion(tmp_path):
    path = tmp_path / "manager" / "jobs.db"
    queue = DeviceQueue(path, capacity=2)
    first = queue.enqueue("z", {"program": {"b": 2, "a": 1}})
    second = queue.enqueue("a", {})
    queue = DeviceQueue(path, capacity=2)
    assert queue.pending() == [first, second]
    assert first["payload_sha256"] == hashlib.sha256(b'{"program":{"a":1,"b":2}}').hexdigest()
    assert queue.enqueue("z", {"program": {"a": 1, "b": 2}}) == first
    with pytest.raises(ValueError, match="different payload"):
        queue.enqueue("z", {"program": {"b": 1}})
    with pytest.raises(QueueFull):
        queue.enqueue("third", {})

    terminal = queue.cancel("z", "operator cancelled")
    assert queue.cancel("z") == terminal
    queue = DeviceQueue(path, capacity=2)
    third = queue.enqueue("third", {})
    assert queue.pending() == [second, third]
    assert queue.enqueue("z", first["payload"]) == terminal
    with pytest.raises(ValueError, match="different payload"):
        queue.enqueue("z", {})
    assert queue.reserve("z", "target", "GPU-1") is None


def _race(path, action):
    managers = [DeviceQueue(path, capacity=2) for _ in range(2)]
    barrier = Barrier(2)

    def run(index):
        barrier.wait(timeout=10)
        return action(managers[index], index)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, range(2)))


def test_concurrent_replay_and_backpressure(tmp_path):
    path = tmp_path / "jobs.db"
    one, two = _race(path, lambda q, _: q.enqueue("replayed", {}))
    assert one == two

    def submit(queue, index):
        try:
            return queue.enqueue(str(index), {})
        except QueueFull:
            return None

    rows = _race(path, submit)
    assert rows.count(None) == 1
    assert DeviceQueue(path).pending() == [one, *filter(None, rows)]


@pytest.mark.parametrize("other", [
    ("a", "second", "GPU-2"),  # Same request, alternative receiver
    ("b", "first", "GPU-2"),   # Same receiver
    ("b", "second", "gpu-1"),  # Same device under a different route
])
def test_only_one_reservation_can_win(tmp_path, other):
    path = tmp_path / "jobs.db"
    queue = DeviceQueue(path)
    queue.enqueue("a", {})
    queue.enqueue("b", {})
    proposals = [("a", "first", "GPU-1"), other]
    rows = _race(path, lambda q, index: q.reserve(*proposals[index]))
    assert rows.count(None) == 1
    assert sum(row["attempts"] for row in queue.pending()) == 1


def test_ambiguous_publication_retains_both_leases_until_confirmed_finish(tmp_path):
    path = tmp_path / "jobs.db"
    queue = DeviceQueue(path, clock=lambda: 1)
    queue.enqueue("one", {})
    queue.enqueue("two", {})
    generation = queue.reserve("one", "spark", "GPU-1")["generation"]
    with pytest.raises(ValueError):
        queue.activate("one", generation=generation)
    for transition in ("publishing", "activate"):
        row = getattr(queue, transition)("one", generation=generation)
        row = queue.note("one", "receiver timeout", generation=generation)
        assert row["reason"] == "receiver timeout"
        queue = DeviceQueue(path, clock=lambda: 10**10)
        assert queue.get("one") == row == getattr(queue, transition)("one", generation=generation)
        with pytest.raises(ValueError):
            queue.retry("one", "receiver timeout", generation=generation)
        with pytest.raises(ValueError):
            queue.cancel("one")
        assert queue.reserve("one", "alternative", "GPU-2") is None
        assert queue.reserve("two", "spark", "GPU-2") is None
        assert queue.reserve("two", "alias", "GPU-1") is None
    completed = queue.finish("one", generation=generation)
    assert completed == queue.finish("one", generation=generation)
    assert completed["target_id"] == "spark" and completed["gpu_uuid"] == "GPU-1"
    with pytest.raises(ValueError):
        queue.finish("one", "failed", generation=generation)
    assert queue.reserve("two", "spark", "GPU-1")["attempts"] == 1


def test_failed_preflight_releases_leases_and_blocks_at_budget_until_resume(tmp_path):
    path = tmp_path / "jobs.db"
    now = 100.0
    queue = DeviceQueue(path, capacity=2, clock=lambda: now)
    queue.enqueue("one", {})
    queue.enqueue("two", {})
    for attempt, target in enumerate(("a", "b", "a"), start=1):
        reservation = queue.reserve("one", target, "GPU-1")
        assert reservation["attempts"] == attempt
        row = queue.retry("one", "unreachable", generation=reservation["generation"])
        assert row["last_target_id"] == target and row["reason"] == "unreachable"
        assert row["target_id"] is None and row["gpu_uuid"] is None
        queue = DeviceQueue(path, capacity=2, clock=lambda: now)
        assert queue.get("one") == row
        if attempt < 3:
            assert row["next_attempt_at"] == now + attempt
            assert queue.reserve("one", "b", "GPU-1") is None
            now += attempt
    assert row["state"] == "blocked"
    with pytest.raises(QueueFull):
        queue.enqueue("three", {})
    now += 3600
    assert queue.reserve("one", "b", "GPU-1") is None
    other = queue.reserve("two", "a", "GPU-1")
    queue.finish("two", "failed", "preflight", generation=other["generation"])
    assert queue.resume("one")["state"] == "queued"
    assert queue.reserve("one", "b", "GPU-1")["attempts"] == 1


def test_cancel_and_reserve_are_mutually_exclusive(tmp_path):
    path = tmp_path / "jobs.db"
    queue = DeviceQueue(path)
    queue.enqueue("one", {})

    def compete(manager, index):
        if index:
            return manager.reserve("one", "spark", "GPU-1")
        try:
            return manager.cancel("one")
        except ValueError:
            return None

    results = _race(path, compete)
    assert results.count(None) == 1
    assert queue.get("one") in results
    assert queue.get("one")["state"] in ("cancelled", "reserved")


def test_generation_prevents_stale_release_or_publication_after_resume(tmp_path):
    path = tmp_path / "jobs.db"
    queue = DeviceQueue(path, max_attempts=1)
    queue.enqueue("one", {})
    old = queue.reserve("one", "a", "GPU-1")["generation"]
    for invalid in (None, True, 1.0):
        with pytest.raises(ValueError, match="generation"):
            queue.publishing("one", generation=invalid)
    queue.retry("one", "preflight", generation=old)
    queue.resume("one")
    current = queue.reserve("one", "a", "GPU-1")
    assert current["attempts"] == 1 and current["generation"] > old
    stale_worker = DeviceQueue(path)
    with pytest.raises(ValueError, match="generation"):
        stale_worker.retry("one", "stale", generation=old)
    with pytest.raises(ValueError, match="generation"):
        stale_worker.publishing("one", generation=old)
    assert queue.get("one") == current
    publishing = queue.publishing("one", generation=current["generation"])
    with pytest.raises(ValueError, match="generation"):
        stale_worker.activate("one", generation=old)
    with pytest.raises(ValueError, match="generation"):
        stale_worker.requeue_unstarted("one", "old fence", generation=old)
    with pytest.raises(ValueError, match="generation"):
        stale_worker.finish("one", generation=old)
    assert queue.get("one") == publishing


def test_fenced_targets_survive_retry_budget_restart_and_resume(tmp_path):
    path = tmp_path / "jobs.db"
    now = 10
    queue = DeviceQueue(path, max_attempts=2, clock=lambda: now)
    assert queue.enqueue("one", {})["fenced_targets"] == []
    queue.enqueue("two", {})
    for target in ("a", "b"):
        generation = queue.reserve("one", target, "GPU-1")["generation"]
        with pytest.raises(ValueError):
            queue.requeue_unstarted("one", "no publication yet", generation=generation)
        queue.publishing("one", generation=generation)
        if target == "a":
            queue.activate("one", generation=generation)
        with pytest.raises(ValueError):
            queue.requeue_unstarted("one", "no durable fence", generation=generation)
        queue.fencing("one", generation=generation)
        waiting = queue.note("one", "fence response lost", generation=generation)
        queue = DeviceQueue(path, max_attempts=2, clock=lambda: now)
        assert waiting["state"] == "fencing" and queue.fencing("one", generation=generation) == waiting
        assert queue.reserve("two", target, "GPU-2") is None
        assert queue.reserve("two", "other", "GPU-1") is None
        with pytest.raises(ValueError):
            queue.cancel("one")
        row = queue.requeue_unstarted("one", "receiver fenced", generation=generation)
        assert row["target_id"] is None and row["gpu_uuid"] is None
        now += 1
    assert row["state"] == "blocked"
    queue = DeviceQueue(path, max_attempts=2, clock=lambda: now)
    assert queue.resume("one")["fenced_targets"] == ["a", "b"]
    for target in ("a", "b"):
        assert queue.reserve("one", target, "GPU-3") is None
        assert queue.get("one")["reason"] == "target_fenced"
    assert [row["request_id"] for row in queue.pending()] == ["one", "two"]
    assert queue.reserve("one", "c", "GPU-1")["attempts"] == 1
    assert queue.reserve("two", "a", "GPU-2")["attempts"] == 1


def test_deferral_and_contention_preserve_cooldown_and_retry_budget(tmp_path):
    now = 100.0
    queue = DeviceQueue(tmp_path / "jobs.db", max_attempts=9, clock=lambda: now)
    queue.enqueue("one", {})
    queue.enqueue("two", {})
    assert queue.defer("one", "no fresh device")["reason"] == "no fresh device"
    other = queue.reserve("two", "b", "GPU-1")
    assert queue.reserve("one", "a", "GPU-1") is None
    assert queue.get("one")["reason"] == "target_or_gpu_busy"
    queue.finish("two", "failed", generation=other["generation"])
    for attempt, seconds in enumerate((1, 2, 4, 8, 16, 32, 60, 60), start=1):
        lease = queue.reserve("one", "a", "GPU-1")
        assert lease["attempts"] == attempt and lease["reason"] is None
        assert queue.defer("one", "late deferral") == lease
        delayed = queue.retry("one", "preflight", generation=lease["generation"])
        assert delayed["next_attempt_at"] == now + seconds
        assert queue.defer("one", "late deferral") == queue.resume("one") == delayed
        now += seconds
    lease = queue.reserve("one", "a", "GPU-1")
    assert queue.retry("one", "preflight", generation=lease["generation"])["state"] == "blocked"
    assert queue.cancel("one")["state"] == "cancelled"


@pytest.mark.parametrize("stage", ["publishing", "active", "fencing"])
def test_confirmed_remote_cancellation_requires_published_owner(tmp_path, stage):
    queue = DeviceQueue(tmp_path / "jobs.db")
    queue.enqueue("one", {})
    queue.enqueue("two", {})
    generation = queue.reserve("one", "target", "GPU-1")["generation"]
    with pytest.raises(ValueError):
        queue.finish("one", "cancelled", generation=generation)
    queue.publishing("one", generation=generation)
    if stage != "publishing":
        queue.activate("one", generation=generation)
    if stage == "fencing":
        queue.fencing("one", generation=generation)
    with pytest.raises(ValueError):
        queue.finish("one", "cancelled", generation=generation + 1)
    closed = queue.finish("one", "cancelled", generation=generation)
    assert closed["state"] == "cancelled" and closed["target_id"] == "target"
    assert queue.reserve("two", "target", "GPU-1")


def test_acceptance_wins_fence_race_without_releasing_leases(tmp_path):
    path = tmp_path / "jobs.db"
    queue = DeviceQueue(path)
    queue.enqueue("one", {})
    queue.enqueue("two", {})
    generation = queue.reserve("one", "target", "GPU-1")["generation"]
    queue.publishing("one", generation=generation)
    queue.activate("one", generation=generation)
    queue.fencing("one", generation=generation)
    restarted = DeviceQueue(path)
    active = restarted.activate("one", generation=generation)
    assert active["state"] == "active" and active["fenced_targets"] == []
    with pytest.raises(ValueError):
        queue.requeue_unstarted("one", "stale fence", generation=generation)
    assert queue.reserve("two", "other", "GPU-1") is None
    assert queue.reserve("two", "target", "GPU-2") is None
    queue.finish("one", generation=generation)
    assert queue.reserve("two", "target", "GPU-1")
