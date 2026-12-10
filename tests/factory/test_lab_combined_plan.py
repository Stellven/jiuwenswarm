"""CPU boundary fixtures; actual Scheduler/GPU qualification is separate."""
import copy
import json

import pytest

from deploy.lab_agent.sol_lab import add_contract_tests
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.lab_report_context import build_context, markdown_context
from jiuwenswarm.factory.lab_discord import build_embed
from test_lab_sol_integration import submission
from test_lab_discord_notifications import (notification_lab, _make_contract_and_package,
    _submit_fixture_report, _wait_for_notification)
from jiuwenswarm.factory.lab_http import RemoteMailbox


def contract():
    return {
        "schema": "factory.contract/2", "contract_id": "combined-fixture", "version": 1,
        "title": "Combined benchmark fixture", "purpose": "Test grouped evaluation custody",
        "scope": {"covers": ["Synthetic boundary fixture"], "excludes": ["Real GPU qualification"]},
        "target": {"profile": "spark-gb10"},
        "subject": {"engine": {"name": "fixture", "revision": "fixture"}},
        "workload": {"tool": "ifbench", "argv": ["--live"], "requests": [
            {"id": "performance", "params": {"repeats": 1}},
            {"id": "gsm8k_sample", "params": {"questions": 3}}]},
        "arms": [{"id": "candidate", "role": "candidate", "summary": "fixture"}],
        "measurement": {"primary": "rate", "metrics": {
            "rate": {"unit": "tokens/s", "better": "higher", "how": "Measured performance"},
            "accuracy": {"unit": "ratio", "better": "higher", "how": "Scored answers"}},
            "protocol": {"repeats": 1, "order": "sequential"}},
        "correctness": {"equivalence": "approximate", "checks": [
            {"id": "quality", "does": "Score requested questions", "applies_to": ["candidate"]}]},
        "execution": {"by": "lab_agent"},
        "extensions": {"factory.ifbench": {"tests": [
            {"id": "speed", "arms": ["candidate"], "measure": ["rate"], "requests": ["performance"]},
            {"id": "answers", "arms": ["candidate"], "check": "quality", "measure": ["accuracy"], "requests": ["gsm8k_sample"]}]}}
    }


def draft(tmp_path, doc):
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(doc))
    with Store(tmp_path / "factory") as store:
        store.create_task({"task_id": "combined", "objective": "fixture", "contract_id": str(path)})
        manager = LabManager(store, Mailbox(tmp_path / "mailbox"), route="mailbox")
        return manager.draft_task("combined", {"candidate": "engine"},
            {"engine": {"kind": "stock", "identity": {"name": "fixture"}}})


def test_native_manager_keeps_grouping_and_adds_independent_sol(tmp_path):
    doc = contract()
    add_contract_tests(doc, submission())
    result = draft(tmp_path, doc)
    assert result["problems"] == []
    rows = {test["id"]: test for test in result["lab_task"]["tests"]}
    assert rows["speed"]["measure"] == ["rate"]
    assert rows["speed"]["requests"] == ["performance"]
    assert rows["answers"]["requests"] == ["gsm8k_sample"]
    assert rows["sol-execbench-0"]["requests"] == ["sol-0"]
    assert rows["sol-execbench-1"]["measure"] == ["sol_kernel_latency_ms"]
    assert sum(row.get("check") == "sol_correctness" for row in rows.values()) == 1


@pytest.mark.parametrize("change", [
    lambda plan: plan[0].update(measure=["unknown"]),
    lambda plan: plan[0].update(requests=["unknown"]),
    lambda plan: plan[1].update(requests=["performance"]),
    lambda plan: plan[0].update(measure=["accuracy"]),
    lambda plan: plan[1].pop("check"),
])
def test_invalid_or_incomplete_pinned_plan_is_rejected(tmp_path, change):
    doc = contract()
    change(doc["extensions"]["factory.ifbench"]["tests"])
    with pytest.raises(ValueError):
        draft(tmp_path, doc)


def plan_fixture():
    pkg = {"package_id": "pkg", "contract": {"sha256": "abc", "document": contract()}, "lab_task": {"tests": []}}
    plan = {"schema": "factory.lab-execution/1", "package_id": "pkg", "contract_sha256": "abc",
        "evidence_mode": "live", "execution_mode": "extracted_oci_native",
        "subjects": [{"model_files": [{"name": "actual.gguf"}],
            "engine": {"name": "llama-server", "image": "sha256:123"}, "hardware": {"gpu": "NVIDIA GB10"}}],
        "benchmarks": [{"benchmark": name, "tool": "lm-eval" if name in ("GSM8K", "RULER") else name, "status": "ok", "sample_count": count,
            "diagnostic_only": name == "Nsight Systems", "evidence": "raw.json"}
            for name, count in [("llama-benchy", 1), ("GSM8K", 3), ("RULER", 2), ("infer-check", 2),
                                ("token probabilities", 2), ("Nsight Systems", 2), ("SOL-ExecBench", 2)]]}
    return pkg, plan


def test_all_tools_visible_in_discord_overview_and_detailed_markdown():
    pkg, plan = plan_fixture()
    context = build_context({}, pkg, {"evaluation-plan.json": plan})
    rendered = markdown_context(context)
    embed = build_embed({"state": "reported", "valid": True, "report": {}}, task_id="fixture", report_context=context)
    field = next(f["value"] for f in embed["fields"] if f["name"] == "Benchmarks / Test cases")
    for row in plan["benchmarks"]:
        assert row["tool"] in field and row["tool"] in rendered
        assert row["benchmark"] in field and row["benchmark"] in rendered
    assert "samples=3" in field and "separate profiling pass" in rendered
    assert "actual.gguf" in rendered and "extracted_oci_native" in rendered


def test_unbound_execution_plan_cannot_claim_observed_tools_or_model():
    pkg, plan = plan_fixture()
    plan["contract_sha256"] = "wrong"
    text = markdown_context(build_context({}, pkg, {"evaluation-plan.json": plan}))
    assert "actual.gguf" not in text and "tool status=ok" not in text


def test_authenticated_native_relay_auto_collects_and_notifies(notification_lab, tmp_path, monkeypatch):
    lab = notification_lab
    monkeypatch.setattr(lab.manager, "_select_target_for_package", lambda *a, **k: "spark-01")
    relay = RemoteMailbox(lab.gateway_url, token="ftok")
    with Store(lab.manager.factory_home) as store:
        _, rid = _make_contract_and_package(store, "forwarded", relay, tmp_path)
    assert lab.manager.req_custody[rid]["_forwarded_notification_authorized"]
    _submit_fixture_report(RemoteMailbox(lab.mailbox_url, token="ltok"), rid, tmp_path)
    lab.manager._collect_forwarded_reports()
    lab.manager.discord_outbox.start()
    receipt = _wait_for_notification(lab.manager.discord_outbox, "forwarded", rid)
    assert receipt["status"] == "sent"
    assert lab.manager.req_custody[rid]["forwarded_collection_complete"]
    lab.manager._collect_forwarded_reports()
    assert lab.manager.discord_outbox.status("forwarded", rid)["message_id"] == receipt["message_id"]


def test_recovered_legacy_custody_does_not_grant_notification_authority(notification_lab, monkeypatch):
    lab = notification_lab
    lab.manager.req_custody["legacy"] = {"request_id": "legacy", "task_id": "old", "target_id": "spark-01", "published": True}
    def unexpected(*a, **k):
        raise AssertionError("Legacy custody must not register notifications")
    monkeypatch.setattr(lab.manager.discord_outbox, "register", unexpected)
    lab.manager._collect_forwarded_reports()


def test_notification_registration_failure_keeps_report_collectible_for_retry(notification_lab, tmp_path, monkeypatch):
    lab = notification_lab
    monkeypatch.setattr(lab.manager, "_select_target_for_package", lambda *a, **k: "spark-01")
    with Store(lab.manager.factory_home) as store:
        _, rid = _make_contract_and_package(store, "retry-notify", RemoteMailbox(lab.gateway_url, token="ftok"), tmp_path)
    _submit_fixture_report(RemoteMailbox(lab.mailbox_url, token="ltok"), rid, tmp_path)
    register = lab.manager.discord_outbox.register
    monkeypatch.setattr(lab.manager.discord_outbox, "register", lambda *a, **k: {"status": "failed"})
    lab.manager._collect_forwarded_reports()
    with Store(lab.manager.factory_home) as store:
        from jiuwenswarm.factory.store import NotFound
        with pytest.raises(NotFound):
            store.read_artifact("retry-notify", rid + ":report.json")
    assert not lab.manager.req_custody[rid]["forwarded_collection_complete"]
    monkeypatch.setattr(lab.manager.discord_outbox, "register", register)
    lab.manager._collect_forwarded_reports()
    assert lab.manager.req_custody[rid]["forwarded_collection_complete"]
    lab.manager.discord_outbox.start()
    assert _wait_for_notification(lab.manager.discord_outbox, "retry-notify", rid)["status"] == "sent"


def test_pinned_combined_budget_reaches_agent_constraints(tmp_path):
    doc = contract()
    doc["extensions"]["factory.ifbench"]["wall_clock_s"] = 5400
    assert draft(tmp_path, doc)["lab_task"]["constraints"]["wall_clock_s"] == 5400



@pytest.mark.parametrize("kind", ["native_build", "artifact"])
def test_combined_draft_preserves_compiled_v2_pins_and_run_authority(tmp_path, monkeypatch, kind):
    from jiuwenswarm.factory.lab_mailbox import canonical, request_id_for
    from jiuwenswarm.factory.lab_manager import package_run_id
    from jiuwenswarm.factory.store import ScopeDenied
    from test_lab_compiled_delivery import successful_build, sha

    monkeypatch.delenv("FACTORY_NODE_ID", raising=False)
    doc = contract()
    pins = dict(
        assembly_recipe=dict(ref="fixture-recipe", sha256="3" * 64),
        model=dict(pack_manifest_sha256="4" * 64, pack_manifest_size=123,
                   source_ref="pack-registry:cpu-fixture"),
        arm=dict(id="candidate", args=[], env={}),
        tests=[dict(id="compiled-evaluation", profiled=False,
                    workload=dict(ref="performance", sha256="1" * 64),
                    benchmark=dict(ref="fixture-benchmark", sha256="2" * 64), repeats=1)])
    doc["extensions"]["factory.compiled-lab-task"] = copy.deepcopy(pins)
    add_contract_tests(doc, submission())
    path = tmp_path / "compiled-combined.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with Store(tmp_path / "factory") as store:
        store.create_task(dict(task_id="compiled", objective="CPU compiled compatibility",
                               contract_id=str(path), constraints={"lab_delivery": "custody"}))
        attempt = successful_build(store, tmp_path, "a" * 40)
        subject = dict(kind=kind, identity=dict(artifact_id=attempt + ":compiled-engine"), transfer="attach")
        if kind == "native_build":
            subject["build_attempt_id"] = attempt
        manager = LabManager(store, RemoteMailbox("http://127.0.0.1:1", token="fixture"), route="mailbox")
        draft = manager.draft_task("compiled", {"candidate": "archive"}, {"archive": subject})
        assert draft["problems"] == []
        rows = {row["id"]: row for row in draft["lab_task"]["tests"]}
        assert rows["speed"]["requests"] == ["performance"]
        assert rows["answers"]["check"] == "quality"
        assert rows["sol-execbench-0"]["requests"] == ["sol-0"]
        composed = manager.compose("compiled", draft["lab_task"], node_id="delivery")
        package = json.loads(store.artifact_bytes("compiled", composed["artifact_id"]))
        assert package["schema"] == "factory.lab-package/2"
        assert package["lab_task"]["tests"] == pins["tests"]
        assert package["lab_task"]["assembly_recipe"] == pins["assembly_recipe"]
        assert package["lab_task"]["model"] == pins["model"]
        assert package["compiled_engine"]["archive"]["sha256"] == store.read_artifact(
            "compiled", attempt + ":compiled-engine")["sha256"]
        sealed = json.loads(package["contract"]["document"])
        for extension in ("factory.ifbench", "factory.sol-execbench", "factory.compiled-lab-task"):
            assert sealed["extensions"][extension] == doc["extensions"][extension]
        calls = []

        def accept(mailbox, submitted, request_id, delivery_key):
            calls.append((request_id, delivery_key))
            assert submitted == package
            return dict(request_id=request_id, custody_receipt=dict(
                schema="factory.lab-custody-receipt/1", package_schema=package["schema"],
                package_id=package["package_id"], payload_sha256=sha(canonical(package).encode()),
                engine_id=composed["engine_id"], arm_id="candidate", role="candidate",
                request_id=request_id, delivery_key=delivery_key, **package["origin"]))

        monkeypatch.setattr(RemoteMailbox, "submit_compiled_package", accept)
        monkeypatch.setattr(RemoteMailbox, "blobs_missing", lambda *a: [])
        with pytest.raises(ScopeDenied, match="originating delivery node"):
            manager.send("compiled", package["package_id"], "combined", actor_node="sibling")
        assert calls == []
        sent = manager.send("compiled", package["package_id"], "combined")
        assert sent["state"] == "custody_acknowledged"
        run_id = package_run_id(package)
        assert sent["request_id"] == request_id_for("compiled", package["package_id"], "combined", run_id=run_id)
        assert sent["request_id"] != request_id_for("compiled", package["package_id"], "combined", run_id="another-run")
        assert calls == [(sent["request_id"], run_id + ":combined")]
        assert manager.send("compiled", package["package_id"], "combined")["request_id"] == sent["request_id"]
        assert len(calls) == 1
        # Compiled intake stays custody-only; it must not claim GPU/report execution.
        with pytest.raises(ValueError, match="only supports custody"):
            manager.send("compiled", package["package_id"], "combined", wait_for_report=True)
