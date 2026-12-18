"""Verify learned selection and native host composition on one sealed CDR menu."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jiuwenswarm.factory import scheduler, scheduler_direct
from jiuwenswarm.factory.ccs.cdr_wave_selector.run import _parse_slots
from jiuwenswarm.factory.matrix_prediction import MatrixPrediction, handle
from jiuwenswarm.factory.factory_selector_source import inspect_decision


NODE = {"node_id": "combine_cdr", "kind": "merge", "depends_on": ["integrate_c1"]}
SLOTS = [
    {"name": "D_data", "dimension": "D", "options": [
        {"name": "stock", "matrix_identity": {"pack_sha256": "a" * 64}, "launch_flags": {"-m": "stock.gguf"}},
        {"name": "quantized", "matrix_identity": {"pack_sha256": "b" * 64},
         "launch_flags": {"-m": "quantized.gguf"}},
    ]},
    {"name": "R_runtime", "dimension": "R", "options": [
        {"name": "stock"},
        {"name": "fast", "launch_flags": {"-fa": "on"}},
    ]},
]


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE).decode().strip()


def context(home):
    return {
        "database": str(home / "predictions.sqlite"), "scope": "matrix-fixture",
        "boundary_number": 0, "campaign_id": "fixture-plan", "case_id": "fixture-case",
        "workload_digest": "8" * 64, "methods": ["additive", "stock"],
        "incumbent_method": "additive", "seed": 42, "history": [],
    }


def grant(prepared):
    return {"approval_id": prepared["subject_sha256"], "operator_id": "fixture-operator",
            "subject_sha256": prepared["subject_sha256"]}


def history(prepared, expected, *, retain=()):
    boundary = prepared["cdr_report"]["prediction"]["boundary"]
    rows = boundary["menu"]
    return [
        {"candidate": row["candidate"], "status": "measured", "parity": True,
         "receipt_digest": format(i + 1, "064x"), "comparison_digest": boundary["comparison_digest"],
         "speed": 100 + 300 * sum(value == expected[key] for key, value in row["choices"].items())}
        for i, row in enumerate(rows) if row["choices"] != expected and row["choices"] not in retain
    ]


class MatrixPredictionTest(unittest.TestCase):
    def test_standard_cdr_selection_and_scheduler_planner(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            prediction_context = {**context(home), "approval_start_boundary": 0,
                                  "approval_end_boundary": 1, "max_new_dispatch": 2}
            selection = {
                "slots": [
                    {"name": "C_compute", "dimension": "C", "options": [
                        {"name": "stock"}, {"name": "vector", "matrix_identity": {"source_sha256": "c" * 64}},
                    ]},
                    *SLOTS,
                ],
                "wave_id": "fixture", "base_commit": "d" * 40, "max_combos": 2,
                "tactics_rules": [{"matrix_options": {"C_compute": "vector", "D_data": "stock",
                                                     "R_runtime": "fast"}}],
            }
            expected = {"C_compute": "vector", "D_data": "quantized", "R_runtime": "fast"}
            request = {"selection": selection, "prediction_context": prediction_context}
            initial = handle({"action": "prepare", **request})
            self.assertEqual(initial["cdr_report"]["funnel"]["raw_total"], 8)
            self.assertEqual(len(initial["cdr_report"]["prediction"]["boundary"]["menu"]), 7)
            native = handle({"action": "select", "selection": selection})
            self.assertNotEqual(native["selected"][1]["choices"], expected)
            prediction_context["history"] = history(initial, expected, retain=(native["selected"][1]["choices"],))
            preparation = handle({"action": "prepare", **request})
            prediction_context["expected_policy"] = preparation["policy"]
            with self.assertRaisesRegex(ValueError, "prior human-approved enrollment"):
                handle({"action": "select", **request})
            handle({"action": "enroll", "grant": grant(preparation), **request})
            picked = handle({"action": "select", **request})
            self.assertEqual(picked["selected"][0], native["selected"][0])
            self.assertEqual(picked["selected"][1]["choices"], expected)
            prediction = picked["cdr_report"]["prediction"]
            self.assertEqual(prediction["strategy"]["policy"]["method"], "additive")
            self.assertEqual(prediction["boundary"]["native_selected_ids"][1],
                             initial["cdr_report"]["matrix"][1]["prediction_candidate"]["id"])
            self.assertGreater(picked["cdr_report"]["matrix"][1]["predicted_tok_s"], 550)
            self.assertEqual(handle({"action": "select", **request}), picked)
            factory = {"home": str(home / "factory"), "task_id": "matrix-dispatch",
                       "node_id": "combine_cdr"}
            dispatched = handle({"action": "dispatch", "factory": factory, **request})
            self.assertEqual(dispatched["selected"], picked["selected"])
            self.assertEqual(dispatched["direct"]["prediction_digest"], prediction["decision_digest"])
            frozen_db = Path(prediction_context["database"]).read_bytes()
            scope = dict(approval_subject=preparation["subject_sha256"], boundary=0,
                         case_id=prediction_context["case_id"], decision_sha256=prediction["decision_digest"])
            diagnostic = inspect_decision(prediction_context, **scope)
            self.assertEqual(diagnostic["status"], "verified")
            self.assertEqual(diagnostic["effective_policy"], prediction["strategy"]["policy"])
            self.assertEqual(diagnostic["trace"]["folds"], prediction["strategy"]["folds"])
            self.assertTrue(any(item["symbol"] == "_rank_methods" for item in diagnostic["sources"][1]["excerpts"]))
            with self.assertRaisesRegex(ValueError, "immutable native boundary"):
                inspect_decision(prediction_context, **dict(scope, decision_sha256="f" * 64))
            self.assertEqual(Path(prediction_context["database"]).read_bytes(), frozen_db)
            stock = {**prediction_context, "scope": "stock", "campaign_id": "stock",
                     "methods": ["stock"], "incumbent_method": "stock"}
            stock_request = {**request, "prediction_context": stock}
            stock_prepared = handle({"action": "prepare", **stock_request})
            stock["expected_policy"] = stock_prepared["policy"]
            handle({"action": "enroll", "grant": grant(stock_prepared), **stock_request})
            stock_result = handle({"action": "dispatch", "factory": {**factory, "task_id": "matrix-stock"},
                                   **stock_request})
            stock_receipt = stock_result["cdr_report"]["prediction"]
            self.assertEqual(stock_result["selected"], preparation["selected"])
            self.assertEqual(stock_receipt["selected_candidate_ids"], stock_receipt["boundary"]["native_selected_ids"])
            self.assertEqual(stock_receipt["boundary"]["menu"], prediction["boundary"]["menu"])
            self.assertEqual(stock_receipt["scores"], {})
            self.assertEqual(stock_receipt["strategy"]["ranking_objective"], "native")
            self.assertEqual(stock_receipt["strategy"]["approved_policies"], [stock_receipt["strategy"]["policy"]])
            self.assertEqual(stock_receipt["strategy"]["policy"]["method"], "stock")
            self.assertEqual(stock_result["direct"]["prediction_digest"], stock_receipt["decision_digest"])
            second_context = {**prediction_context, "boundary_number": 1, "history": [
                *prediction_context["history"], {
                    "candidate": picked["cdr_report"]["matrix"][1]["prediction_candidate"],
                    "status": "measured", "parity": True, "speed": 1100, "receipt_digest": "f" * 64,
                    "comparison_digest": prediction["boundary"]["comparison_digest"],
                },
            ]}
            second_request = {**request, "prediction_context": second_context}
            followup = handle({"action": "prepare", **second_request})
            self.assertEqual(followup["subject_sha256"], preparation["subject_sha256"])
            self.assertNotEqual(followup["snapshot_sha256"], preparation["snapshot_sha256"])
            followup = handle({"action": "dispatch", "factory": {**factory, "task_id": "matrix-next"},
                               **second_request})
            self.assertEqual(followup["selected"][1], native["selected"][1])
            with self.assertRaisesRegex(ValueError, "history differs"):
                handle({"action": "select", **{**second_request, "prediction_context": {
                    **second_context, "workload_digest": "7" * 64,
                }}})
            # A caller's different sealed data pack changes the trusted enrollment subject.
            selection["slots"][1]["options"][1]["matrix_identity"] = {"pack_sha256": "e" * 64}
            with self.assertRaisesRegex(ValueError, "inputs differ"):
                handle({"action": "select", **request})

            selection["slots"][1]["options"][1]["matrix_identity"] = {"pack_sha256": "b" * 64}
            telemetry = {}
            ranker = MatrixPrediction({**prediction_context, "scope": "planner", "boundary_number": 0},
                                      action="prepare")
            slots = _parse_slots(selection["slots"])
            options = {
                "max_combos": 2, "target_profile": "bluezone-sm89", "telemetry_out": telemetry,
                "task": {"source": {"pre_integration_commit": selection["base_commit"]}},
                "additional_negative_rules": selection["tactics_rules"],
            }
            scheduler.plan_matrix_batch(slots, matrix_prediction=ranker, **options)
            planner_context = ranker.context
            planner_context["expected_policy"] = ranker.preparation["policy"]
            enroll = MatrixPrediction(planner_context, action="enroll", grant=grant(ranker.preparation))
            scheduler.plan_matrix_batch(slots, matrix_prediction=enroll, **options)
            selected = scheduler.plan_matrix_batch(slots, matrix_prediction=MatrixPrediction(planner_context), **options)
            self.assertEqual(selected[1].choices, expected)

    def test_direct_combine_composes_selected_compute_patch_with_data_and_runtime(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            repo = home / "source"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "user.name", "test")
            git(repo, "config", "user.email", "test@localhost")
            source = repo / "kernel.cu"
            source.write_text("int width = 1;\n", encoding="utf-8")
            git(repo, "add", "kernel.cu")
            git(repo, "commit", "-qm", "stock")
            base = git(repo, "rev-parse", "HEAD")
            source.write_text("int width = 8;\n", encoding="utf-8")
            git(repo, "commit", "-qam", "variant")
            source_receipt = {"checkout": str(repo), "base_commit": base}
            matrix_context = context(home)
            data_slot, runtime_slot = _parse_slots(SLOTS)
            expected = {"C_integrate_c1": "integrate_c1", "D_data": "quantized", "R_runtime": "stock"}

            class Host:
                def __init__(self):
                    self.home = home
                    self._db = sqlite3.connect(":memory:")
                    self._db.execute("CREATE TABLE observations (task_id, kind, obs_id, \"values\", host_run)")

                def get_task(self, _):
                    return {"constraints": {"deliveries_per_run": 2}, "target": "bluezone-sm89"}

                def append_observation(self, task_id, row):
                    self._db.execute('INSERT INTO observations VALUES (?, ?, ?, ?, ?)', (
                        task_id, row["kind"], row["obs_id"], json.dumps(row["values"]), json.dumps(row["host_run"]),
                    ))
                    self._db.commit()
                    return row

            host = Host()
            self.addCleanup(host._db.close)
            options = {"wave_dir": home / "fixture", "data_slot": data_slot, "runtime_slot": runtime_slot}
            with patch.object(scheduler_direct, "_upstream_diff_receipt", return_value=source_receipt):
                initial = scheduler_direct.try_direct_combine_cdr(
                    host, "fixture", NODE, matrix_prediction=MatrixPrediction(matrix_context, action="prepare"), **options)
                self.assertNotEqual(initial["cdr_report"]["matrix"][1]["choices"], expected)
                matrix_context["history"] = history(initial, expected, retain=(initial["cdr_report"]["matrix"][1]["choices"],))
                prepared = scheduler_direct.try_direct_combine_cdr(
                    host, "fixture", NODE, matrix_prediction=MatrixPrediction(matrix_context, action="prepare"), **options)
                matrix_context["expected_policy"] = prepared["policy"]
                scheduler_direct.try_direct_combine_cdr(
                    host, "fixture", NODE,
                    matrix_prediction=MatrixPrediction(matrix_context, action="enroll", grant=grant(prepared)), **options)
                scheduler_direct.bind_direct_matrix_prediction(host, "fixture", "combine_cdr", context=matrix_context,
                                                              slots=SLOTS)
                result = scheduler_direct.execute_direct_node(host, "fixture", NODE)
            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(manifest["deliveries"][1]["choices"], expected)
            source_binding = manifest["sources"][manifest["deliveries"][1]["source_key"]]
            self.assertTrue(source_binding["ok"], source_binding.get("conflict_receipt"))
            self.assertEqual(git(source_binding["worktree_dir"], "show", "HEAD:kernel.cu"), "int width = 8;")
            self.assertEqual(result["raw_total"], 8)


if __name__ == "__main__":
    unittest.main()
