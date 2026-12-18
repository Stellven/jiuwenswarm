import json
import subprocess
import sys

import pytest

from jiuwenswarm.factory.engine_prediction import handle
from jiuwenswarm.factory.prediction import digest_of


def recipe(flash, batch):
    return {"flash_attention": flash,
            "speculation": {"mode": "ngram-map-k", "batch": batch, "lookup": 8, "exact": True}}


def context(tmp_path):
    request = {
        "database": str(tmp_path / "engine-prediction.sqlite"),
        "campaign_id": "fixture-campaign",
        "case_id": "fixture-case",
        "budget": 2,
        "history": [
            {"recipe": recipe(False, 2), "tok_s": 100.0, "correct": True, "report_sha256": digest_of("first")},
            {"recipe": recipe(True, 2), "tok_s": 200.0, "correct": True, "report_sha256": digest_of("second")},
        ],
        "plan_digest": digest_of("test-plan"),
        "recipes": [recipe(False, 4), recipe(True, 4), recipe(True, 6)],
        "executable_sha256": digest_of("test-binary"),
    }
    grant = {key: request[key] for key in ("campaign_id", "case_id", "budget", "plan_digest")}
    grant.update(approval_id="test-explicit-grant", operator_id="fixture-owner", method="additive")
    return request, grant


def test_engine_prediction_cli_selects_and_retains_exact_fitted_decision(tmp_path):
    request, grant = context(tmp_path)

    def cli(action, **extra):
        command = [sys.executable, "-B", "-m", "jiuwenswarm.factory.engine_prediction"]
        process = subprocess.run(command, input=json.dumps({**request, "action": action, **extra}),
                                 capture_output=True, text=True, timeout=45)
        result = json.loads(process.stdout)
        assert process.returncode == 0, result
        return result

    enrolled = cli("enroll", grant=grant)
    assert enrolled == cli("enroll", grant=grant)
    reserved = cli("reserve", request_id="wave-1")
    assert reserved["recipe"] == recipe(True, 4)
    assert reserved["forecast"] == pytest.approx(166.66666666667)
    assert reserved["reason"] == "Highest additive ridge forecast"
    assert reserved["policy"] == enrolled["policy"]
    assert reserved == cli("reserve", request_id="wave-1")
    assert cli("verify", request_id="wave-1", decision_digest=reserved["decision_digest"])["verified"]
    with pytest.raises(ValueError, match="awaits its Lab receipt"):
        handle({**request, "action": "reserve", "request_id": "wave-2"})
    receipt = {
        "request_id": "wave-1", "decision_digest": reserved["decision_digest"],
        "recipe": reserved["recipe"], "report_sha256": digest_of("terminal-report"),
        "tok_s": 999.0, "correct": False,
    }
    with pytest.raises(ValueError, match="disagrees"):
        handle({**request, **receipt, "action": "record", "recipe": recipe(False, 4)})
    recorded = cli("record", **receipt)
    assert recorded == cli("record", **receipt)
    assert recorded["observation"]["correct"] is False
    assert cli("reserve", request_id="wave-1")["observation"] == recorded["observation"]
    saved = cli("verify", request_id="wave-1", decision_digest=reserved["decision_digest"])
    assert saved["verified"] and saved["observation"] == recorded["observation"]
    with pytest.raises(ValueError, match="does not match"):
        handle({**request, "action": "verify", "request_id": "wave-1", "decision_digest": digest_of("wrong")})
    next_choice = cli("reserve", request_id="wave-2")
    assert next_choice["recipe"] == recipe(True, 6)
    assert next_choice["forecast"] == pytest.approx(reserved["forecast"])
    cli("record", request_id="wave-2", decision_digest=next_choice["decision_digest"],
        recipe=next_choice["recipe"], report_sha256=digest_of("second-new-report"), tok_s=190, correct=True)
    with pytest.raises(ValueError, match="budget exhausted"):
        handle({**request, "action": "reserve", "request_id": "wave-3"})


def test_engine_prediction_rejects_unapproved_inputs_and_campaign_drift(tmp_path):
    request, grant = context(tmp_path)
    with pytest.raises(ValueError, match="prior human-approved"):
        handle({**request, "action": "reserve", "request_id": "wave-1"})
    with pytest.raises(ValueError, match="Exact human approval"):
        handle({**request, "action": "enroll"})
    with pytest.raises(ValueError, match="Exact human approval"):
        handle({**request, "action": "enroll", "grant": {**grant, "budget": 3}})
    with pytest.raises(ValueError, match="previously measured"):
        handle({**request, "action": "enroll", "grant": grant, "recipes": [recipe(True, 2), recipe(True, 4)]})
    handle({**request, "action": "enroll", "grant": grant})
    with pytest.raises(ValueError, match="frozen enrollment"):
        handle({**request, "action": "reserve", "request_id": "wave-1",
                "recipes": [recipe(True, 6), recipe(True, 4), recipe(False, 4)]})
    with pytest.raises(KeyError):
        handle({**request, "action": "verify", "request_id": "wave-1"})
    with pytest.raises(ValueError, match="frozen enrollment"):
        handle({**request, "action": "reserve", "request_id": "wave-1", "executable_sha256": digest_of("different")})



def test_adaptive_engine_prediction_switches_on_prior_paired_evidence(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3

    from jiuwenswarm.factory.engine_prediction import replay_prediction
    from jiuwenswarm.factory.prediction import decision_document, snapshot_from_dict
    from jiuwenswarm.factory import prediction_adaptive

    request, legacy_grant = context(tmp_path)
    samples = [
        (True, 5, 4, 149.0625),
        (True, 6, 4, 149.0625),
        (True, 2, 4, 149.0625),
        (True, 6, 32, 405.0),
        (False, 3, 4, 114.0625),
        (False, 7, 16, 100.0),
        (False, 7, 32, 125.0),
        (False, 3, 32, 125.0),
    ]

    def observed(index, flash, batch, lookup, speed, correct=True):
        settings = recipe(flash, batch)
        settings["speculation"]["lookup"] = lookup
        return {"recipe": settings, "tok_s": speed, "correct": correct,
                "report_sha256": digest_of(["history", index])}

    history = [observed(i, *sample) for i, sample in enumerate(samples)]
    history.insert(3, observed("incorrect", False, 2, 1, 8000, correct=False))
    request.update(methods=["additive", "quadratic_ridge", "stock", "botorch", "tabpfn"],
                   incumbent_method="additive", history=history)

    find_spec = prediction_adaptive.find_spec
    monkeypatch.setattr(prediction_adaptive, "find_spec", lambda name: None if name == "botorch" else find_spec(name))
    monkeypatch.delenv("RSI_TABPFN_CHECKPOINT", raising=False)
    grant = {**legacy_grant, "methods": request["methods"]}
    del grant["method"]

    with pytest.raises(ValueError, match="Exact human approval"):
        handle({**request, "action": "enroll", "grant": {**grant, "methods": ["additive", "stock"]}})
    enrolled = handle({**request, "action": "enroll", "grant": grant})
    decision = {**request, "request_id": "wave-one"}
    preview = handle({**decision, "action": "recommend"})
    strategy = preview["strategy"]
    assert strategy["controller"] == enrolled["policy"]
    assert strategy["approved_policies"] == enrolled["policies"]
    assert preview["policy"]["method"] == "quadratic_ridge"
    assert strategy["prior_receipts"] == [row["report_sha256"] for row in history]
    assert strategy["passing_count"] == 8
    assert strategy["folds"] == [
        {"report_sha256": row["report_sha256"], "training_count": index}
        for index, row in enumerate(history[-3:], start=5)
    ]
    assert strategy["policy_errors"]["quadratic_ridge"]["mean_error"] < strategy["policy_errors"]["additive"]["mean_error"]
    assert "botorch" in strategy["unavailable"]["botorch"]
    assert strategy["unavailable"]["tabpfn"]
    assert preview["recipe"] in request["recipes"]

    with pytest.raises(ValueError, match="strategy digest"):
        handle({**decision, "action": "reserve"})
    with pytest.raises(ValueError, match="mismatched prediction strategy"):
        handle({**decision, "action": "reserve", "strategy_digest": digest_of("tampered")})
    with pytest.raises(ValueError, match="frozen enrollment"):
        handle({**decision, "action": "recommend", "incumbent_method": "stock"})

    reserve = handle({**decision, "action": "reserve", "strategy_digest": preview["strategy_digest"]})
    assert reserve == {**preview, "action": "reserve"}
    receipt = {**decision, "decision_digest": reserve["decision_digest"], "recipe": reserve["recipe"],
               "report_sha256": digest_of("wave-one-UC6"), "tok_s": 178, "correct": True}
    recorded = handle({**receipt, "action": "record"})
    assert recorded == handle({**receipt, "action": "record"})
    with closing(sqlite3.connect(request["database"])) as connection:
        row = connection.execute("SELECT snapshot, decision FROM prediction_reservation").fetchone()
    saved = snapshot_from_dict(json.loads(row[0]))
    expected = json.loads(row[1])
    actual = replay_prediction(saved, strategy=expected["strategy"])
    assert digest_of(decision_document(actual)) == reserve["decision_digest"]
    assert actual.strategy == strategy
    with pytest.raises(ValueError, match="controller disagrees"):
        replay_prediction(saved, strategy={**strategy, "requested_incumbent": "stock"})
    verified = handle({**decision, "action": "verify", "strategy_digest": preview["strategy_digest"]})
    assert verified["verified"] and verified["observation"] == recorded["observation"]

    followup = handle({**request, "action": "recommend", "request_id": "wave-two"})
    assert followup["recipe"] != preview["recipe"]
    assert followup["strategy"]["prior_receipts"][-1] == receipt["report_sha256"]
    assert followup["strategy"]["passing_count"] == 9


def test_adaptive_uses_approved_stock_to_gather_evidence(tmp_path):
    request, grant = context(tmp_path)
    request.update(methods=["additive", "stock"], history=request["history"][:1])
    del grant["method"]
    grant["methods"] = request["methods"]
    handle({**request, "action": "enroll", "grant": grant})
    first = handle({**request, "action": "recommend", "request_id": "wave-one"})
    assert first["policy"]["method"] == "stock"
    assert first["recipe"] == request["recipes"][0]
    assert first["strategy"]["policy_errors"] == {}


def test_retained_granite_campaign():
    """Replay approved decisions without re-enrolling, writing to a journal or starting a Lab job."""
    from contextlib import closing
    import hashlib
    import os
    from pathlib import Path
    import sqlite3
    import xml.etree.ElementTree as ET

    from jiuwenswarm.factory.engine_prediction import replay_prediction
    from jiuwenswarm.factory.prediction import decision_document, snapshot_from_dict
    from jiuwenswarm.factory.scheduler import admit_engine_experiment

    root = os.getenv('RSI_GRANITE_ARCHIVE')
    if not root:
        pytest.skip('Set RSI_GRANITE_ARCHIVE to a retained single-objective prediction campaign')
    root = Path(root).resolve()
    campaign = json.loads((root / 'verified-replay.json').read_bytes())
    waves = campaign['waves']
    assert campaign['status'] == 'verified'
    assert len(waves) == campaign['managed_waves'] == campaign['uc6_passes'] == campaign['prediction_waves'] > 0

    def readonly(path):
        return closing(sqlite3.connect((root / path).as_uri() + '?mode=ro', uri=True))

    with readonly('prediction.sqlite') as db, readonly('operations/controller/journal.sqlite') as journal:
        db.row_factory = sqlite3.Row
        released = set()
        for wave in waves:
            request = wave['prediction']['request_id']
            row, = db.execute('SELECT * FROM prediction_reservation WHERE request_id = ?', (request,))
            frozen = snapshot_from_dict(json.loads(row['snapshot']))
            saved = json.loads(row['decision'])
            forecast = replay_prediction(frozen, strategy=saved.get('strategy'))
            assert frozen.context.case_id == campaign['case_id']
            assert frozen.decision_id == request
            assert digest_of(decision_document(forecast)) == row['decision_digest'] == digest_of(saved)
            assert forecast.candidate.id == row['candidate_id'] == wave['prediction']['candidate_id']
            assert len(frozen.observations) == wave['prediction']['released_observations']
            assert released <= {obs.receipt_digest for obs in frozen.observations}
            assert all(obs.candidate.id != forecast.candidate.id for obs in frozen.observations)

            events = []
            for prefix in ('engine-prediction-reserved', 'engine-experiment-dispatched', 'engine-experiment-received',
                           'managed-wave-verified', 'engine-prediction-recorded'):
                key = prefix + '/' + wave['job_id']
                event, = journal.execute('SELECT seq,payload FROM events WHERE id = ?', (key,))
                events.append(event)
            assert all(a[0] < b[0] for a, b in zip(events, events[1:]))
            reserved, job, lab, proof, recorded = (json.loads(event[1]) for event in events)
            pins = job['cross_run_decision']['prediction']
            assert job['case_id'] == campaign['case_id'] == recorded['case_id']
            assert pins['request_id'] == recorded['request_id'] == request
            assert pins['decision_digest'] == reserved['decision']['decision_digest'] == row['decision_digest']
            assert pins['snapshot_digest'] == wave['prediction']['snapshot_digest'] == forecast.snapshot_digest
            assert job['recipe'] == wave['recipe'] == reserved['decision']['recipe']
            assert digest_of({'executable_sha256': wave['executable_sha256'], 'recipe': job['recipe']}) == forecast.candidate.id
            assert admit_engine_experiment(job) == lab['scheduler']

            obs = json.loads(row['observation'])
            report = wave['manager_report_sha256']
            assert report == lab['report_sha256'] == proof['report_sha256'] == recorded['report_sha256']
            assert report == obs['receipt_digest'] == row['receipt_digest'] and report not in released
            assert obs['candidate'] == saved['candidate'] and obs['status'] == 'measured'
            assert obs['parity'] is recorded['correct'] is wave['parity']
            assert obs['speed'] == pytest.approx(recorded['tok_s'])
            objective = recorded.get('objective', 'standard')
            expected = wave['first_seen']['tok_s'] if objective == 'first_seen' else wave['tok_s']
            assert obs['speed'] == pytest.approx(expected)
            assert proof['request_id'] == wave['request_id']
            files = (root / 'operations/managed-evidence').glob(wave['request_id'] + '-*/uc6.xml')
            xml = next(data for path in files if hashlib.sha256(data := path.read_bytes()).hexdigest() == wave['junit_sha256'])
            case, = ET.fromstring(xml).findall('.//testcase')
            assert case.get('name') == 'test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry'
            assert all(case.find(kind) is None for kind in ('skipped', 'error', 'failure'))
            properties = {p.get('name'): p.get('value') for p in case.findall('.//property')}
            assert properties['request_id'] == wave['request_id'] and properties['report_sha256'] == report
            released.add(report)
