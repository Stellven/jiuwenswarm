"""A queued diagnostic references a verified report without copying its launch plan."""
import json

import pytest

from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.store import Store
from test_lab_device_experiments import lab  # noqa: F401
from test_lab_forwarded_http_e2e import _report
from test_lab_rsi_features import _run_adapter_subprocess, _write_mock_llama_server


def _reported(lab, *, valid=True):
    start, workers, _ = lab
    manager = start()
    submitted = manager.submit_experiment(dict(
        wait=False, target_profile="spark-gb10", target_affinity="a",
        prompts=["Original workload"], auto_request_diagnosis=False,
    ))
    record = manager.runs[submitted["run_id"]]
    manager._publish_experiment(record)
    manager.dispatcher.tick()
    manager._publish_experiment(record)
    request_id = record["request_id"]
    worker = workers["a"]
    if valid:
        _report(worker, request_id, worker.package(request_id))
    else:
        LabAgent(worker).accept(request_id)
        worker.post(request_id, "lab", "report", dict(outcome="completed", results=[]))
    manager._collect_experiment(record)
    manager.dispatcher.tick()
    assert record["state"] == "reported" and record["report_valid"] is valid
    return manager, manager.run(record["run_id"])


def _followup(report):
    return dict(wait=False, target_profile="spark-gb10", target_affinity="b", idem_key="linked",
                diagnostic_tests=["streaming_latency", "repeat_variance"],
                source_request_id=report["request_id"], source_report_sha256=report["report_sha256"],
                diagnostic_question="Is the first token delay reproducible?")


def test_queued_diagnostic_preserves_admitted_plan_and_private_question_across_restart(lab):
    start, workers, busy = lab
    manager, report = _reported(lab)
    payload = _followup(report)
    admitted = manager.submit_experiment(payload)
    assert admitted["target_id"] is None and admitted["request_id"] is None
    assert admitted["source_request_id"] == report["request_id"]
    assert admitted["source_report_sha256"] == report["report_sha256"]
    assert payload["diagnostic_question"] not in json.dumps(manager.list_experiments())
    manager.close()

    # Restart before publication with different defaults. Only future admissions should change.
    config = json.loads(manager.config_path.read_text())
    config["optional_diagnostics"] = {"streaming_latency": {"default_params": {"n_predict": 24}}}
    manager.config_path.write_text(json.dumps(config))
    manager = start()
    assert manager.optional_diagnostics_catalog()["streaming_latency"]["default_params"]["n_predict"] == 24
    assert manager.submit_experiment(payload) == admitted
    with pytest.raises(ValueError, match="different inputs"):
        manager.submit_experiment(dict(payload, diagnostic_question="What changed?"))

    busy.add("b")
    record = manager.runs[admitted["run_id"]]
    manager._publish_experiment(record)
    manager.dispatcher.tick()
    assert not workers["b"].requests()
    assert payload["diagnostic_question"] not in json.dumps(manager.list_delivery_queue())
    busy.clear()
    manager.dispatcher.tick()
    manager._publish_experiment(record)
    replayed = manager.submit_experiment(payload)
    assert replayed["target_id"] == "b" and replayed["request_id"] != report["request_id"]
    assert payload["diagnostic_question"] not in json.dumps(manager.list_runs())
    package = workers["b"].package(replayed["request_id"])
    loop = package["contract"]["document"]["extensions"]["factory.lab-loop"]
    assert "prompts" not in loop
    assert loop["diagnostic_source"] == {
        "request_id": report["request_id"],
        "report_sha256": report["report_sha256"],
        "question": payload["diagnostic_question"],
    }
    assert [probe["id"] for probe in loop["diagnostic_tests"]] == payload["diagnostic_tests"]
    assert loop["diagnostic_tests"][0]["params"]["n_predict"] == 12


def test_link_requires_complete_verified_reference_and_bounded_plan(lab):
    manager, report = _reported(lab)
    payload = _followup(report)
    for key in ("source_request_id", "source_report_sha256", "diagnostic_question"):
        incomplete = payload.copy()
        incomplete.pop(key)
        with pytest.raises(ValueError, match="source_request_id"):
            manager.submit_experiment(incomplete)

    three = payload["diagnostic_tests"] + ["prefill_sweep"]
    for changes, reason in (
        (dict(source_request_id="not-a-request"), "source_request_id"),
        (dict(source_report_sha256="bad-digest"), "source_report_sha256"),
        (dict(diagnostic_question=" "), "question"),
        (dict(diagnostic_question="x" * 601), "question"),
        (dict(diagnostic_question="Send timings to operator@example.org"), "sensitive"),
        (dict(source_request_id="labreq-" + "1" * 24), "Unknown"),
        (dict(source_report_sha256="1" * 64), "verified"),
        (dict(purpose="acceptance_validation"), "one or two"),
        (dict(diagnostic_tests=[]), "one or two"),
        (dict(diagnostic_tests=three), "one or two"),
        (dict(diagnostic_source={"question": "forged"}), "source report fields"),
        (dict(lab_loop_ext={"diagnostic_source": {"question": "forged"}}), "source report fields"),
    ):
        with pytest.raises(ValueError, match=reason):
            manager.submit_experiment({**payload, **changes})
    assert manager.list_runs() == [report]
    standalone = manager.submit_experiment(dict(wait=False, target_profile="spark-gb10", diagnostic_tests=three))
    assert standalone["diagnostic_tests"] == three and "source_request_id" not in standalone


def test_invalid_report_is_ineligible_even_when_its_digest_matches(lab):
    manager, report = _reported(lab, valid=False)
    with pytest.raises(ValueError, match="verified"):
        manager.submit_experiment(_followup(report))


def test_matching_digest_does_not_authorize_a_corrupted_report(lab):
    manager, report = _reported(lab)
    with Store(manager.factory_home) as store:
        envelope = store.read_artifact(report["task_id"], report["request_id"] + ":report.json")
        (store.home / envelope["location"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="damaged"):
        manager.submit_experiment(_followup(report))


def test_wrong_source_stays_invalid_even_after_reindexing(lab, tmp_path):
    _, workers, _ = lab
    manager, report = _reported(lab)
    model = tmp_path / "fixture.gguf"
    model.write_bytes(b"gguf-placeholder")
    payload = dict(_followup(report), diagnostic_tests=["streaming_latency"], prompts=["baseline"],
                   llama_server=str(_write_mock_llama_server(tmp_path)), model_path=str(model))
    record = manager.runs[manager.submit_experiment(payload)["run_id"]]
    manager._publish_experiment(record)
    manager.dispatcher.tick()
    manager._publish_experiment(record)
    rid, box = record["request_id"], workers["b"]
    agent = LabAgent(box)
    agent.accept(rid)
    result, _, output = _run_adapter_subprocess(tmp_path, rid, box.package(rid))
    files = {p.name: p for p in (output / "files").iterdir() if p.is_file()}
    assert agent.check_report(rid, result, files) == []
    attachment = files.pop("diagnostics.json")
    assert any("diagnostics.json" in e for e in agent.check_report(rid, result, files))
    files["diagnostics.json"] = attachment
    evidence = json.loads(attachment.read_text())
    for fields in (dict(requested=["repeat_variance"]), dict(diagnostics={}),
                   dict(source=dict(evidence["source"], question="Different question")),
                   dict(source=dict(evidence["source"], report_sha256="c" * 64))):
        attachment.write_text(json.dumps({**evidence, **fields}))
        assert any("sealed request" in e for e in agent.check_report(rid, result, files))

    # A stale worker can bypass its local checker and send correctly hashed, unrelated evidence.
    refs = agent._attach(rid, files)
    box.post(rid, "lab", "report", agent.complete_report(rid, result, refs), refs)
    manager._collect_experiment(record)
    assert record["report_valid"] is False and "sealed request" in record["problems"][0]
    assert record["indexed_measurements"] == 0 and record["diagnosis_request"] is None
    manager.index.rebuild_from_store()
    assert manager.index.query({"request_id": rid})["count"] == 0
    assert manager.index.query({"request_id": report["request_id"]})["count"] > 0
