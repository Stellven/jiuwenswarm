"""Offline RSI author fixture through the real discovery and native matrix boundaries."""
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from jiuwenswarm.factory import matrix_discovery, matrix_program
from jiuwenswarm.factory.matrix_prediction import MatrixPrediction, handle
from jiuwenswarm.factory.prediction import AdapterUnavailable, digest_of
from test_matrix_prediction import SLOTS, context, grant, history


# Synthetic author output exercises arithmetic only. It is not a performance claim.
DEFINITION = {
    "hypothesis": "The forecast changes if the training mean and Additive disagree.",
    "source": {"url": "https://example.org/fixture", "license": "Fixture only", "revision": "1"},
    "forecast": {"div": [{"add": [{"get": ["additive"]}, {"get": ["mean"]}]}, {"value": 2}]},
}


def cli(*, rejected=False, **packet):
    result = subprocess.run([sys.executable, "-B", "-m", "jiuwenswarm.factory.matrix_discovery"],
                            input=json.dumps(packet), capture_output=True, text=True, timeout=90)
    if result.returncode != int(rejected):
        raise AssertionError(result.stdout + result.stderr)
    return json.loads(result.stdout)


class MatrixDiscoveryTest(unittest.TestCase):
    def test_numeric_language_has_no_untrusted_paths_or_code(self):
        too_large = {"get": ["additive"]}
        for _ in range(7):
            too_large = {"add": [too_large, {"value": 1}]}
        for expression in ({"get": ["history"]}, {"exec": "anything"}, {"get": ["mean"]},
                           {"value": True}, {"value": float("inf")}, too_large):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                matrix_program.validate({**DEFINITION, "forecast": expression})
        with self.assertRaises(ValueError):
            matrix_program.validate({**DEFINITION, "patch": "outside the contract"})
        self.assertEqual(matrix_discovery.handle({"action": "prepare", "prediction_context": {"history": []}})
                         ["status"], "insufficient_evidence")

    def test_screen_then_enroll_only_exact_trial_and_score_native_menu(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = context(Path(folder))
            slots = [{"name": "C_compute", "dimension": "C", "options": [
                {"name": "stock"}, {"name": "vector", "matrix_identity": {"source_sha256": "c" * 64}},
            ]}, *SLOTS]
            selection = {"slots": slots, "wave_id": "fixture", "base_commit": "d" * 40, "max_combos": 2}
            request = {"selection": selection, "prediction_context": ctx}
            initial = handle({"action": "prepare", **request})
            expected = {"C_compute": "vector", "D_data": "quantized", "R_runtime": "fast"}
            ctx["history"] = history(initial, expected)[:5]
            prepared = cli(action="prepare", prediction_context=ctx)
            self.assertEqual(prepared["status"], "ready")
            self.assertNotIn(ctx["history"][-1]["receipt_digest"], json.dumps(prepared))
            changed = deepcopy(ctx)
            changed["history"][-1]["speed"] += 99
            self.assertEqual(cli(action="prepare", prediction_context=changed), prepared)

            broken = {**DEFINITION, "forecast": {"div": [{"get": ["additive"]}, {"value": 0}]}}
            failure = cli(action="qualify", prediction_context=ctx, definition=broken, rejected=True,
                          brief_sha256=prepared["brief_sha256"], author_sha256=digest_of("bad fixture"))
            self.assertEqual(failure["status"], "rejected")
            self.assertEqual(failure["code"], "screen_rejected")
            self.assertNotIn("candidate", failure)
            bad_brief = cli(action="qualify", prediction_context=ctx, definition=broken, rejected=True,
                            brief_sha256=digest_of("different brief"), author_sha256=digest_of("bad fixture"))
            self.assertEqual(bad_brief["status"], "rejected")
            self.assertNotIn("code", bad_brief)
            self.assertIn("Changed author brief", bad_brief["error"])
            result = cli(action="qualify", prediction_context=ctx, definition=DEFINITION,
                         brief_sha256=prepared["brief_sha256"], author_sha256=digest_of("fixture author"))
            self.assertEqual(result["status"], "qualified_for_isolated_trial")
            self.assertEqual(result["comparison"]["action"], "keep")
            self.assertEqual(result["comparison"]["warmup_count"], 3)
            candidate = result["candidate"]
            # Reconstruct the original prefix from a Node JSON number round trip.
            for row in ctx["history"]:
                row["candidate"]["features"] = [int(v) if v == int(v) else v for v in row["candidate"]["features"]]
            ctx.update(campaign_id="future", scope="future-isolated",
                       generated_candidate=candidate, methods=["rsi_generated", "stock"],
                       incumbent_method="rsi_generated")
            trial = handle({"action": "prepare", **request})
            ctx["expected_policy"] = trial["policy"]
            with self.assertRaisesRegex(ValueError, "prior human-approved"):
                handle({"action": "select", **request})
            with self.assertRaisesRegex(ValueError, "Exact human approval"):
                handle({"action": "enroll", "grant": grant(initial), **request})

            forged = deepcopy(request)
            fc = forged["prediction_context"]["generated_candidate"]
            fc["comparison_sha256"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "sealed definition"):
                handle({"action": "prepare", **forged})
            # Even recomputing the public hash cannot substitute for independent screening.
            fc["revision"] = digest_of({k: v for k, v in fc.items() if k != "revision"})
            stale = handle({"action": "prepare", **forged})
            with self.assertRaisesRegex(ValueError, "qualification replay"):
                handle({"action": "enroll", "grant": grant(stale), **forged})
            self.assertFalse(Path(ctx["database"]).exists())

            handle({"action": "enroll", "grant": grant(trial), **request})
            picked = handle({"action": "select", **request})
            receipt = picked["cdr_report"]["prediction"]
            self.assertEqual(receipt["strategy"]["policy"], {
                "method": "rsi_generated", "revision": candidate["revision"]})
            self.assertEqual(set(receipt["scores"]), {r["candidate"]["id"] for r in receipt["boundary"]["menu"]})
            self.assertEqual(picked["selected"][0], initial["selected"][0])
            self.assertEqual(handle({"action": "select", **request}), picked)
            # An identical model cannot displace the incumbent in comparison mode.
            origin = {**ctx, "campaign_id": candidate["origin_campaign_id"]}
            tied = cli(action="qualify", prediction_context=origin,
                       definition={**DEFINITION, "forecast": {"get": ["additive"]}},
                       brief_sha256=prepared["brief_sha256"], author_sha256=digest_of("fixture tied author"))
            comparison = {**ctx, "campaign_id": "comparison", "scope": "comparison",
                          "generated_candidate": tied["candidate"],
                          "methods": ["additive", "rsi_generated", "stock"], "incumbent_method": "additive"}
            comparable = {**request, "prediction_context": comparison}
            plan = handle({"action": "prepare", **comparable})
            comparison["expected_policy"] = plan["policy"]
            handle({"action": "enroll", "grant": grant(plan), **comparable})
            dispatched = handle({"action": "dispatch", **comparable,
                                 "factory": {"home": str(Path(folder) / "factory"), "task_id": "compare",
                                             "node_id": "combine_cdr"}})
            trace = dispatched["cdr_report"]["prediction"]["strategy"]
            self.assertEqual(trace["policy"]["method"], "additive")
            self.assertEqual(trace["policy_errors"]["additive"], trace["policy_errors"]["rsi_generated"])
            self.assertEqual(trace["approved_policies"][1]["revision"], tied["candidate"]["revision"])

            fallback = {**comparison, "scope": "fallback", "campaign_id": "fallback"}
            fallback_request = {**request, "prediction_context": fallback}
            fallback_plan = handle({"action": "prepare", **fallback_request})
            fallback["expected_policy"] = fallback_plan["policy"]
            handle({"action": "enroll", "grant": grant(fallback_plan), **fallback_request})
            with patch.object(MatrixPrediction, "_forecast_matrix",
                              side_effect=AdapterUnavailable("Fixture full-menu fit failed")) as failed_fit:
                retained = handle({"action": "select", **fallback_request})
            failed_fit.assert_called_once()
            self.assertEqual(failed_fit.call_args.args[1], "additive")
            self.assertEqual(retained["selected"], fallback_plan["selected"])
            strategy = retained["cdr_report"]["prediction"]["strategy"]
            self.assertEqual(strategy["policy"]["method"], "stock")
            self.assertEqual(strategy["ranking_objective"], "native")
            self.assertEqual(strategy["unavailable"]["additive"], "Fixture full-menu fit failed")
            # A challenger that clears the rule is eligible on a later isolated boundary.
            ascending = [{**row, "speed": 100 + 120 * i} for i, row in enumerate(origin["history"])]
            rising_origin = {**origin, "history": ascending}
            rising_brief = cli(action="prepare", prediction_context=rising_origin)
            improved = cli(action="qualify", prediction_context=rising_origin,
                           definition={**DEFINITION, "forecast": {"max": [{"get": ["additive"]}, {"value": 350}]}},
                           brief_sha256=rising_brief["brief_sha256"], author_sha256=digest_of("fixture rising author"))
            earned = {**comparison, "campaign_id": "earned", "scope": "earned", "history": ascending,
                      "generated_candidate": improved["candidate"]}
            earned_request = {**request, "prediction_context": earned}
            earned_plan = handle({"action": "prepare", **earned_request})
            earned["expected_policy"] = earned_plan["policy"]
            handle({"action": "enroll", "grant": grant(earned_plan), **earned_request})
            chosen = handle({"action": "dispatch", **earned_request,
                             "factory": {"home": str(Path(folder) / "factory"), "task_id": "earned",
                                         "node_id": "combine_cdr"}})
            strategy = chosen["cdr_report"]["prediction"]["strategy"]
            self.assertEqual(strategy["incumbent"], "additive")
            self.assertEqual(strategy["policy"]["revision"], improved["candidate"]["revision"])
            errors = strategy["policy_errors"]
            self.assertGreaterEqual(errors["additive"]["mean_error"] - errors["rsi_generated"]["mean_error"],
                                    strategy["rule"]["min_mean_gain"])
            ctx["history"] = changed["history"]
            with self.assertRaisesRegex(ValueError, "history"):
                handle({"action": "select", **request})
