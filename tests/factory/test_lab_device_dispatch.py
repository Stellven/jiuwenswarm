"""Exercise the actual Manager and four authenticated HTTP mailboxes on loopback."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread

from jsonschema import Draft202012Validator
import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError, now

PC, DGX = "bluezone-sm89", "spark-gb10"
PROFILES = {"pc-a": PC, "pc-b": PC, "spark-a": DGX, "spark-b": DGX}


def rid(n):
    return f"labreq-{n:016x}"


def uuid(n):
    return f"GPU-12345678-1111-2222-3333-{n:012x}"


def heart(worker, gpu, *, busy=False, free=16 << 30):
    worker.publish_device(dict(observed_at=now(), gpu_uuid=uuid(gpu), lease_owner=None,
                               free_vram_bytes=free, busy=busy))


def package(n, profile, **control):
    document = {"extensions": {"factory.lab-control": control}}
    if profile:
        document["target"] = {"profile": profile}
    return dict(package_id=f"p{n}", contract=dict(document=document), lab_task={},
                origin={"task_id": f"task-{n}"})


def send(api, n, profile=PC, **control):
    api.open_request(rid(n), package(n, profile, **control))
    return api.post(rid(n), "factory", "request", {"package_id": f"p{n}"})


@pytest.fixture
def cluster(tmp_path):
    servers = []

    def serve(server):
        t = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        t.start()
        servers.append((server, t))
        return "http://%s:%s" % server.server_address

    token = tmp_path / "factory.token"
    token.write_text("factory")
    rsi = tmp_path / "rsi.token"
    rsi.write_text("rsi")
    targets, workers = [], {}
    for i, (name, profile) in enumerate(PROFILES.items()):
        workers[name] = box = Mailbox(tmp_path / name)
        url = serve(MailboxServer(("127.0.0.1", 0), box, dict(lab="worker", factory="factory")))
        targets.append(dict(target_id=name, team_id="team", enabled=True, profile=profile,
                            factory_token_file=str(token), mailbox_url=url))
        heart(box, i)
    config = tmp_path / "manager.json"
    config.write_text(json.dumps(dict(factory_home=str(tmp_path / "factory"), targets=targets,
                                      factory_token_file=str(token), rsi_token_file=str(rsi),
                                      device_queue=dict(enabled=True), allow_spillover=False)))
    manager = NSparkLabManager(config)
    url = serve(ThreadingHTTPServer(("127.0.0.1", 0), make_handler(manager)))
    try:
        yield manager, RemoteMailbox(url, token="factory", cache=tmp_path / "client", retries=1), workers
    finally:
        manager.close()
        for server, t in reversed(servers):
            server.shutdown()
            server.server_close()
            t.join(3)


def test_concurrent_submissions_run_on_four_devices_in_receipt_order(cluster):
    mgr, api, workers = cluster
    dispatcher = mgr.dispatcher
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda n: send(api, n, PC if n < 4 else DGX), range(6)))
    before = api.delivery_queue_snapshot()
    expected = [j["request_id"] for j in before["pending"] if j["request_id"] < rid(4)]
    assert len(before["pending"]) == len(before["deliveries"]) == 6
    assert all(d["state"] == "idle" for d in before["devices"])
    assert all("payload" not in j for j in before["pending"])
    assert all(not box.requests() for box in workers.values())
    dispatcher.tick()
    snapshot = api.delivery_queue_snapshot()
    assert [j["request_id"] for j in snapshot["pending"] if j["state"] == "queued"] == expected[2:]
    assert len({d["lease_owner"] for d in snapshot["devices"]}) == 4
    assert all(d["state"] == "busy" and not d["queue_depth"] for d in snapshot["devices"])
    for index, (tid, box) in enumerate(workers.items()):
        job_id, = box.requests()
        assert box.package(job_id)["contract"]["document"]["target"]["profile"] == PROFILES[tid]
        assert box.latest(job_id, "request")["body"]["dispatch_gpu_uuid"] == uuid(index)
        assert api.latest(job_id, "request")["body"] == {"package_id": box.package(job_id)["package_id"]}
        assert mgr.resolve_request_target(job_id, "factory") == tid
        assert api.package(job_id) == box.package(job_id)
    workers["pc-a"].post(expected[0], "lab", "failed", {"reason": "finished"})
    assert api.thread(expected[0])["state"] == "failed"
    dispatcher.tick()
    assert dispatcher.queue.get(expected[0])["state"] == "failed"
    assert dispatcher.queue.get(expected[2])["target_id"] == "pc-a"
    assert dispatcher.queue.get(expected[3])["state"] == "queued"


def test_uuid_alias_idle_profile_and_vram_limits(cluster):
    mgr, api, workers = cluster
    heart(workers["pc-b"], 0)
    heart(workers["spark-a"], 2, free=None)
    heart(workers["spark-b"], 3, free=80 << 30)
    send(api, 1)
    send(api, 2)
    send(api, 3, None, eligible_profiles=[PC, DGX], min_free_vram_bytes=32 << 30)
    send(api, 4, DGX, min_free_vram_bytes=1)
    mgr.dispatcher.tick()
    jobs = mgr.dispatcher.queue.pending()
    assert [j["target_id"] for j in jobs] == ["pc-a", None, "spark-b", None]
    assert [j["attempts"] for j in jobs] == [1, 0, 1, 0]
    assert workers["pc-b"].requests() == []
    assert not workers["spark-a"].requests()
    with pytest.raises(RemoteError):
        send(api, 5, PC, eligible_profiles=[DGX])
    with pytest.raises(RemoteError):
        send(api, 6, PC, team_id="other")
    with pytest.raises(RemoteError):
        send(api, 7, PC, target_affinity="spark-a")
    with pytest.raises(RemoteError):
        api.open_request(rid(8), dict(package(8, PC), release={"document": {"engine": {"requires": {"profile": DGX}}}}))


def test_worker_assignment_preserves_the_factory_message_on_replay(cluster):
    mgr, api, workers = cluster
    package_id = "labpkg-" + "c" * 32
    api.open_request(rid(1), dict(package(1, PC, min_free_vram_bytes=1024), package_id=package_id))
    body = dict(package_id=package_id, lab_task_id="task", purpose="measurement", lab_profile=PC)
    with pytest.raises(RemoteError):
        api.post(rid(1), "factory", "request", dict(body, dispatch_gpu_uuid=uuid(1)))
    with pytest.raises(RemoteError):
        api.post(rid(1), "factory", "request", dict(body, dispatch_min_free_vram_bytes=1))
    submitted = api.post(rid(1), "factory", "request", body)
    mgr.dispatcher.tick()
    schema = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/schemas/lab-message-1.schema.json"
    validate = Draft202012Validator(json.loads(schema.read_text())).validate
    worker_message = workers["pc-a"].latest(rid(1), "request")
    validate(worker_message)
    assert worker_message["body"] == dict(body, dispatch_gpu_uuid=uuid(0), dispatch_min_free_vram_bytes=1024)
    assert api.post(rid(1), "factory", "request", body) == submitted
    replay, = api.thread(rid(1))["messages"]
    validate(replay)
    assert replay["body"] == body
    assert len(workers["pc-a"].thread(rid(1))["messages"]) == 1


def test_worker_cannot_run_under_the_wrong_profile(cluster, monkeypatch):
    mgr, api, workers = cluster
    probe = mgr.probe_target

    def miswired(tid):
        info = probe(tid)
        info["health"]["body"]["device"]["profile"] = DGX if tid == "pc-a" else PROFILES[tid]
        return info

    monkeypatch.setattr(mgr, "probe_target", miswired)
    send(api, 1)
    mgr.dispatcher.tick()
    assert not workers["pc-a"].requests()
    assert workers["pc-b"].requests() == [rid(1)]
    assert next(d for d in api.delivery_queue_snapshot()["devices"] if d["target_id"] == "pc-a")["state"] == "unavailable"


def test_spark_shared_memory_headroom_is_visible_and_checked(cluster):
    mgr, api, workers = cluster
    workers["spark-b"].publish_device(dict(observed_at=now(), gpu_uuid=uuid(3), lease_owner=None,
                                            free_vram_bytes=None, profile=DGX, available_unified_bytes=96 << 30, busy=False))
    send(api, 1, DGX, min_free_vram_bytes=100 << 30)
    send(api, 2, DGX, min_free_vram_bytes=80 << 30)
    mgr.dispatcher.tick()
    assert [job["target_id"] for job in mgr.dispatcher.queue.pending()] == [None, "spark-b"]
    view = next(row for row in api.delivery_queue_snapshot()["devices"] if row["target_id"] == "spark-b")
    assert view["available_unified_bytes"] == 96 << 30 and view["free_vram_bytes"] is None


def test_stale_busy_offline_and_pinned_hosts(cluster, monkeypatch):
    mgr, api, workers = cluster
    send(api, 1, target_affinity="pc-a")
    send(api, 2)
    send(api, 3, DGX)
    send(api, 4, DGX)
    heart(workers["pc-a"], 0, busy=True)
    stale = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    probe = mgr.probe_target

    def offline(tid):
        info = probe(tid)
        if tid == "spark-a":
            info["health"] = {"reachable": False}
        if tid == "spark-b":
            info["health"]["body"]["device"]["observed_at"] = stale
        return info

    monkeypatch.setattr(mgr, "probe_target", offline)
    mgr.dispatcher.tick()
    assert [j["target_id"] for j in mgr.dispatcher.queue.pending()] == [None, "pc-b", None, None]
    devices = api.delivery_queue_snapshot()["devices"]
    states = {d["target_id"]: d["state"] for d in devices}
    assert {d["target_id"]: d["queue_depth"] for d in devices if d["queue_depth"]} == {"pc-a": 1}
    assert states == {"pc-a": "busy", "pc-b": "busy", "spark-a": "offline", "spark-b": "stale"}
    heart(workers["pc-a"], 0)
    monkeypatch.setattr(mgr, "probe_target", probe)
    mgr.dispatcher.tick()
    assert [j["target_id"] for j in mgr.dispatcher.queue.pending()] == list(workers)


def test_only_factory_can_read_admission_after_queue_commit(cluster):
    manager, api, _ = cluster
    api.open_request(rid(1), package(1, DGX))
    digest = manager.dispatcher.metadata(rid(1))["package_sha256"]
    assert api.device_queue_sequence(rid(1), digest) is None
    api.post(rid(1), "factory", "request", {"package_id": "p1"})
    original = api.device_queue_sequence(rid(1), digest)
    assert original == manager.dispatcher.queue.get(rid(1))["sequence"]
    with pytest.raises(RemoteError) as denied:
        RemoteMailbox(api.url, token="rsi").device_queue_sequence(rid(1), digest)
    assert denied.value.status == 403
    manager.dispatcher.tick()
    assert api.device_queue_sequence(rid(1), digest) == original


def test_integrity_backpressure_cancel_and_replay(cluster, tmp_path):
    mgr, api, workers = cluster
    mgr.dispatcher.queue.capacity = 1
    request = send(api, 1)
    assert send(api, 1) == request
    with pytest.raises(RemoteError) as changed:
        api.post(rid(1), "factory", "request", {"package_id": "different"})
    assert changed.value.status == 409
    with pytest.raises(RemoteError) as full:
        send(api, 2)
    assert full.value.status == 429 and not api.latest(rid(2), "request")
    api.post(rid(1), "factory", "cancel", {})
    assert api.thread(rid(1))["state"] == "cancelled"
    source = tmp_path / "input"
    source.write_bytes(b"factory input")
    ref = api.attach(rid(2), source, "input.bin")
    api.post(rid(2), "factory", "request", {}, [ref])
    mgr.dispatcher.tick()
    assert workers["pc-a"].file_path(rid(2), ref).read_bytes() == source.read_bytes()
    assert not any(rid(1) in box.requests() for box in workers.values())
    assert mgr.dispatcher.queue.get(rid(2))["state"] == "active"


def test_preflight_budget_resume_and_avoiding_last_failed_target(cluster, monkeypatch):
    mgr, api, workers = cluster
    dispatcher, queue = mgr.dispatcher, mgr.dispatcher.queue
    queue.max_attempts = 1
    send(api, 1)
    transfer = dispatcher._transfer

    def fail_after_staging(*args):
        transfer(*args)
        raise OSError("lost connection")

    monkeypatch.setattr(dispatcher, "_transfer", fail_after_staging)
    dispatcher.tick()
    assert queue.get(rid(1))["state"] == "blocked"
    assert not workers["pc-a"].latest(rid(1), "request")
    assert mgr.reconcile_gateway_state()["recovered_requests"] == []
    assert mgr.resolve_request_target(rid(1), "factory") is None
    path = f"/v1/queue/{rid(1)}/resume"
    with pytest.raises(RemoteError) as denied:
        RemoteMailbox(api.url, token="rsi")._call("POST", path, {})
    assert denied.value.status == 403
    api._call("POST", path, {})
    monkeypatch.setattr(dispatcher, "_transfer", transfer)
    dispatcher.tick()
    assert queue.get(rid(1))["target_id"] == "pc-b"
    assert workers["pc-b"].latest(rid(1), "request")


def test_lost_publication_ack_and_disconnect_keep_exclusive_lease(cluster, monkeypatch):
    mgr, api, workers = cluster
    send(api, 1)
    post = RemoteMailbox.post

    def lose_ack(self, *args, **kwargs):
        post(self, *args, **kwargs)
        raise OSError("reply lost")

    monkeypatch.setattr(RemoteMailbox, "post", lose_ack)
    mgr.dispatcher.tick()
    assert mgr.dispatcher.queue.get(rid(1))["state"] == "publishing"
    workers["pc-a"].post(rid(1), "lab", "accepted")
    restarted = NSparkLabManager(mgr.config_path)
    try:
        probe = restarted.probe_target
        monkeypatch.setattr(restarted, "probe_target", lambda tid: (
            {"health": {"reachable": False}} if tid == "pc-a" else probe(tid)))
        restarted.reconcile_gateway_state()
        restarted.dispatcher.tick()
        assert restarted.dispatcher.queue.get(rid(1))["state"] == "publishing"
        assert not workers["pc-b"].requests()
        monkeypatch.setattr(restarted, "probe_target", probe)
        restarted.dispatcher.tick()
        assert restarted.dispatcher.queue.get(rid(1))["state"] == "active"
        assert restarted.resolve_request_target(rid(1), "factory") == "pc-a"
        heart(workers["pc-a"], 0, busy=True)
        restarted.dispatcher.tick()
        assert not workers["pc-b"].requests()
        assert [m["type"] for m in workers["pc-a"].thread(rid(1))["messages"]] == ["request", "accepted"]
    finally:
        restarted.close()


def test_fence_ack_lost_after_hold_and_worker_cancellation(cluster, monkeypatch):
    mgr, api, workers = cluster
    queue = mgr.dispatcher.queue
    send(api, 1)
    mgr.dispatcher.tick()
    a = workers["pc-a"]
    a.set_delivery_readiness(rid(1), False, "Operator approval")
    mgr.dispatcher.tick()
    assert queue.get(rid(1))["reason"] == "preparation_hold"
    a.set_delivery_readiness(rid(1), False, "Target configuration: model unavailable")
    close = RemoteMailbox.close_if_unclaimed

    def lost(self, request_id):
        assert close(self, request_id)
        raise OSError("lost fence acknowledgement")

    monkeypatch.setattr(RemoteMailbox, "close_if_unclaimed", lost)
    mgr.dispatcher.tick()
    assert queue.get(rid(1))["state"] == "fencing"
    a.post(rid(1), "lab", "cancelled")
    monkeypatch.setattr(RemoteMailbox, "close_if_unclaimed", close)
    mgr.dispatcher.tick()
    assert queue.get(rid(1))["state"] == "queued"
    assert mgr.resolve_request_target(rid(1), "factory") is None
    with pytest.raises(MailboxError):
        a.post(rid(1), "lab", "accepted")
    queue.clock = lambda: 10**10
    mgr.dispatcher.tick()
    assert mgr.req_custody[rid(1)]["target_id"] == "pc-b"
    assert queue.get(rid(1))["fenced_targets"] == ["pc-a"]
    assert [r["target_id"] for r in api.delivery_queue_snapshot()["deliveries"]] == ["pc-b"]


def test_slow_transfer_does_not_stall_later_submissions_or_allow_a_second_dispatcher(cluster, monkeypatch):
    mgr, api, workers = cluster
    started, release, second = Event(), Event(), Event()
    transfer, activate = mgr.dispatcher._transfer, mgr.dispatcher._activate

    def stall(job, mailbox):
        if job["request_id"] == rid(1):
            started.set()
            assert release.wait(10)
        transfer(job, mailbox)

    def confirm(job):
        result = activate(job)
        if job["request_id"] == rid(2):
            second.set()
        return result

    monkeypatch.setattr(mgr.dispatcher, "_transfer", stall)
    monkeypatch.setattr(mgr.dispatcher, "_activate", confirm)
    send(api, 1)
    thread = Thread(target=mgr.dispatcher.run, daemon=True)
    thread.start()
    try:
        assert started.wait(5)
        mgr.dispatcher.tick()
        assert not workers["pc-a"].requests()
        send(api, 2)
        assert second.wait(5)
        assert workers["pc-b"].requests() == [rid(2)]
        assert mgr.dispatcher.queue.get(rid(1))["state"] == "reserved"
    finally:
        release.set()
        mgr._stop.set()
        thread.join(5)
    assert not thread.is_alive()
    assert workers["pc-a"].requests() == [rid(1)]


def test_busy_gpu_alias_cannot_advertise_a_second_idle_slot(cluster):
    mgr, api, workers = cluster
    heart(workers["pc-b"], 0, busy=True)
    send(api, 1)
    mgr.dispatcher.tick()
    assert mgr.dispatcher.queue.get(rid(1))["attempts"] == 0
    assert not workers["pc-a"].requests()


def test_operator_hold_between_readiness_check_and_closure_wins(cluster, monkeypatch):
    mgr, api, workers = cluster
    send(api, 1)
    mgr.dispatcher.tick()
    a = workers["pc-a"]
    heart(a, 0, busy=True)
    close = a.close_if_unclaimed

    def place_hold(request_id):
        a.set_delivery_readiness(request_id, False, "Awaiting approval")
        return close(request_id)

    with monkeypatch.context() as patch:
        patch.setattr(a, "close_if_unclaimed", place_hold)
        mgr.dispatcher.tick()
    mgr.dispatcher.tick()
    job = mgr.dispatcher.queue.get(rid(1))
    assert job["state"] == "active" and job["reason"] == "preparation_hold"
    assert not workers["pc-b"].requests()
    assert a.thread(rid(1))["state"] == "requested"


def test_crash_before_post_requires_original_receiver_to_reject_late_publish(cluster, monkeypatch):
    mgr, api, workers = cluster
    send(api, 1)
    with monkeypatch.context() as patch:
        patch.setattr(mgr.dispatcher, "_post", lambda *_: None)
        mgr.dispatcher.tick()
    job = mgr.dispatcher.queue.get(rid(1))
    assert job["state"] == "publishing" and not workers["pc-a"].delivery_queue()
    heart(workers["pc-a"], 0, busy=True)
    restarted = NSparkLabManager(mgr.config_path)
    try:
        restarted.dispatcher.tick()
        queued = restarted.dispatcher.queue.get(rid(1))
        assert queued["state"] == "queued" and queued["fenced_targets"] == ["pc-a"]
        with pytest.raises(MailboxError):
            workers["pc-a"].post(rid(1), "factory", "request", job["payload"]["body"])
        restarted.dispatcher.queue.clock = lambda: queued["next_attempt_at"]
        restarted.dispatcher.tick()
        assert restarted.resolve_request_target(rid(1), "factory") == "pc-b"
    finally:
        restarted.close()


def test_absent_publication_uses_bounded_retries_with_original_lease(cluster, monkeypatch):
    mgr, api, workers = cluster
    send(api, 1, target_affinity="pc-a")
    queue = mgr.dispatcher.queue
    attempts = []
    with monkeypatch.context() as patch:
        def drop_post(job, mb):
            attempts.append(job["target_id"])
            raise OSError("connection reset before request")
        patch.setattr(mgr.dispatcher, "_post", drop_post)
        for i in range(6):
            queue.clock = lambda: 100 + i * 10
            mgr.dispatcher.tick()
    assert attempts == ["pc-a"] * queue.max_attempts
    held = queue.get(rid(1))
    assert held["state"] == "publishing" and held["reason"] == "publication_retry_exhausted"
    assert not workers["pc-b"].requests()
    api._call("POST", f"/v1/queue/{rid(1)}/resume", {})
    mgr.dispatcher.tick()
    assert queue.get(rid(1))["generation"] == held["generation"]
    assert queue.get(rid(1))["state"] == "active"


def test_local_cancel_recovery_restores_original_reason_once(cluster, monkeypatch):
    mgr, api, _ = cluster
    send(api, 1)
    body = {"reason": "Stopped by operator"}
    with monkeypatch.context() as patch:
        patch.setattr(mgr.dispatcher, "_recover_cancellations", lambda: None)
        mgr.dispatcher.cancel(rid(1), body)
    assert not mgr.dispatcher.queue.pending()
    restarted = NSparkLabManager(mgr.config_path)
    try:
        assert restarted.dispatcher.queue.pending_cancellations() == []
        restarted.dispatcher.tick()
        assert api.thread(rid(1))["state"] == "cancelled"
        assert api.post(rid(1), "factory", "cancel", body)["body"] == body
        assert [m["type"] for m in api.thread(rid(1))["messages"]] == ["request", "cancel", "cancelled"]
    finally:
        restarted.close()


@pytest.mark.parametrize("cancel_first", [True, False])
def test_cancel_and_fence_are_mutually_exclusive(cluster, monkeypatch, cancel_first):
    mgr, api, workers = cluster
    send(api, 1)
    mgr.dispatcher.tick()
    worker = workers["pc-a"]
    heart(worker, 0, busy=True)
    close = worker.close_if_unclaimed
    stale_client = mgr._mailbox("pc-a", "factory")

    def race(request_id):
        if cancel_first:
            stale_client.post(request_id, "factory", "cancel", {})
        released = close(request_id)
        if not cancel_first:
            with pytest.raises(RemoteError) as stale:
                stale_client.post(request_id, "factory", "cancel", {})
            assert stale.value.status == 409
        return released

    with monkeypatch.context() as patch:
        patch.setattr(worker, "close_if_unclaimed", race)
        mgr.dispatcher.tick()
    mgr.dispatcher.queue.clock = lambda: 10**10
    mgr.dispatcher.tick()
    if cancel_first:
        assert worker.thread(rid(1))["state"] == "cancel_requested"
        assert mgr.resolve_request_target(rid(1), "factory") == "pc-a"
        assert not workers["pc-b"].requests()
    else:
        assert mgr.resolve_request_target(rid(1), "factory") == "pc-b"


def test_sealed_factory_send_replay_and_report_through_gateway(cluster, tmp_path):
    from jiuwenswarm.factory.store import Store
    from test_lab_forwarded_http_e2e import _compose, _report

    mgr, api, workers = cluster
    task_id = "device-dispatch-native"
    with Store(mgr.factory_home) as store:
        factory, composed, sealed = _compose(store, tmp_path, api, task_id)

        def send_once():
            return factory.send(task_id, composed["package_id"], "same-key", actor_node="deliver-combined")

        request_id = send_once()["request_id"]
        assert send_once()["request_id"] == request_id
        assert not mgr.resolve_request_target(request_id, "factory")
        mgr.dispatcher.tick()
        assert mgr.resolve_request_target(request_id, "factory") == "spark-a"
        assert send_once()["request_id"] == request_id
        assert api.package(request_id) == sealed
        _report(workers["spark-a"], request_id, sealed)
        mgr.dispatcher.tick()
        assert mgr.dispatcher.queue.get(request_id)["state"] == "completed"
        assert send_once()["request_id"] == request_id
        result = factory.report(task_id, request_id)
        assert result["state"] == "reported" and result["valid"]
        assert len(workers["spark-a"].delivery_queue()) == 1
