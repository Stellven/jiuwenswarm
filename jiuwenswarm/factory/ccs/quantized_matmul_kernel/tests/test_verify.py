import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CAPSULE = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
sys.path.insert(0, str(CAPSULE))
from run import verify

GATE = "LLAMA_QMM_SWITCH"
PREFIX = "quantized_matmul_kernel"
NEW_FILE = "ggml/src/ggml-cuda/qmm-switch.cuh"
EXISTING = "ggml/src/ggml-cuda/mmvq.cu"
PROTECTED = "ggml/src/ggml-cuda/vecdotq.cuh"
ARM_KERNEL = "ggml/src/ggml-cpu/arch/arm/quants.c"
GOOD_GATE = 'gate != nullptr && std::strcmp(gate, "1") == 0'


class VerifyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name)
        for name, text in ((PROTECTED, "int stock_protected;\n"), (EXISTING, "int stock_existing;\n")):
            (self.checkout / name).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / name).write_text(text)
        self.git("init", "-q", "--template=")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "Fixture base")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.checkout), *args],
                              check=True, capture_output=True, text=True).stdout

    def inputs(self, filename=None, **extra):
        inputs = {"checkout": str(self.checkout), **extra}
        if filename is not None:
            inputs["diff_path"] = str(FIXTURES / filename)
        return inputs

    def patch(self, name, text):
        path = self.checkout / name
        path.write_bytes(text.encode())
        return str(path)

    def get_check(self, output, name):
        return next(check for check in output["checks"] if check["name"] == name)

    def assert_status(self, output, name, status):
        self.assertEqual(self.get_check(output, name)["status"], status, output)

    def candidate(self):
        return (FIXTURES / "good.diff").read_text()

    def apply_good(self):
        self.git("apply", str(FIXTURES / "good.diff"))
        return self.checkout / NEW_FILE

    def verify_with_path(self, path):
        packet = {"capability": "verify", "inputs": {
            "checkout": str(self.checkout), "diff_path": str(FIXTURES / "good.diff"),
        }}
        child = subprocess.run(
            [sys.executable, "-B", str(CAPSULE / "run.py")], input=json.dumps(packet),
            env={**os.environ, "PATH": str(path)}, text=True, capture_output=True, check=True,
        )
        reply = json.loads(child.stdout)
        self.assertEqual(reply["outcome"], "ok")
        return reply["outputs"]

    def test_missing_compiler(self):
        tools = self.checkout / "tools-on-path"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        output = self.verify_with_path(tools)
        missing = [row for row in output["checks"] if "missing_tool" in row]
        self.assertEqual([row["missing_tool"] for row in missing], ["g++"], output)
        self.assertEqual(missing[0]["status"], "skipped")
        self.assertEqual(missing[0]["stage"], "native CC execution")
        self.assertTrue(missing[0]["detail"].strip())
        self.assertFalse(output["done"])
        self.assertTrue(any(row["stage"] == "native CC execution" and row["status"] == "pass"
                            for row in output["checks"]))
        self.assertFalse(any(row["stage"] == "compile" and row["status"] == "pass"
                             for row in output["checks"]))

    def test_postimage_error_has_no_compile_evidence(self):
        with patch("run.materialize", side_effect=OSError("Cannot stage candidate")):
            output = verify(self.inputs("good.diff"))
        row = self.get_check(output, "new_files_syntax")
        self.assertFalse(output["done"])
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["stage"], "native CC execution")
        self.assertIn("Cannot stage candidate", row["detail"])

    def test_missing_git(self):
        tools = self.checkout / "empty-path"
        tools.mkdir()
        output = self.verify_with_path(tools)
        self.assertFalse(output["done"])
        self.assertEqual(len(output["checks"]), 1, output)
        row = output["checks"][0]
        self.assertEqual(row["missing_tool"], "git")
        self.assertEqual(row["stage"], "native CC execution")
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(row["detail"].strip())

    def test_good_diff_native_packet(self):
        packet = {"capability": "verify", "inputs": self.inputs("good.diff")}
        child = subprocess.run([sys.executable, "-B", str(CAPSULE / "run.py")],
                               input=json.dumps(packet), capture_output=True, text=True, check=True)
        result = json.loads(child.stdout)
        self.assertEqual(result["outcome"], "ok")
        output = result["outputs"]
        self.assertEqual(output["done"], shutil.which("g++") is not None, output)
        for name in ("allowed_paths", "protected_paths", "git_apply_check", "env_gate_default_off",
                     "activation_markers", "stats_fields", "gate_unset_silence"):
            self.assert_status(output, name, "pass")
        if shutil.which("g++"):
            self.assert_status(output, "new_files_syntax", "pass")
            self.assertEqual(self.get_check(output, "new_files_syntax")["stage"], "compile")
        else:
            self.assert_status(output, "new_files_syntax", "skipped")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_gate_silence_fixtures(self):
        for kind, expected in (("positive", "pass"), ("negative", "inconclusive")):
            with self.subTest(kind=kind):
                out = verify(self.inputs(f"gate-silence-{kind}.diff"))
                checks = {item["name"]: item for item in out["checks"]}
                self.assertEqual(out["done"], shutil.which("g++") is not None, checks)
                self.assertEqual(checks["gate_unset_silence"]["status"], expected, checks)
                if kind == "negative":
                    self.assertIn("No preceding local", checks["gate_unset_silence"]["detail"])

    def test_verifier_rejects_marker_in_unset_branch(self):
        out = verify(self.inputs("unset-branch.diff"))
        self.assertFalse(out["done"])
        check = self.get_check(out, "gate_unset_silence")
        self.assertEqual(check["status"], "fail", out)
        self.assertIn("recognized unset-", check["detail"])

    def test_protected_path(self):
        output = verify(self.inputs("protected-file.diff"))
        self.assertFalse(output["done"])
        self.assert_status(output, "allowed_paths", "fail")
        self.assert_status(output, "protected_paths", "fail")
        self.assert_status(output, "git_apply_check", "pass")
        self.assert_status(output, "new_files_syntax", "skipped")

    def test_arm_offload_scope_and_c_gate(self):
        path = self.checkout / ARM_KERNEL
        path.parent.mkdir(parents=True)
        path.write_text("int stock_arm_kernel;\n")
        self.git("add", ARM_KERNEL)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "ARM base")
        path.write_text(
            'void init_arm_kernel(void) {\n'
            '    const char *gate = getenv("LLAMA_QMM_SWITCH");\n'
            '    const bool enabled = gate != NULL && strcmp(gate, "1") == 0;\n'
            '    if (!gate) return;\n'
            '    if (!enabled) {\n'
            '        GGML_LOG_INFO("quantized_matmul_kernel: inactive (fixture)");\n'
            '        return;\n'
            '    }\n'
            '    GGML_LOG_INFO("quantized_matmul_kernel: active");\n'
            '    GGML_LOG_INFO("quantized_matmul_kernel: stats calls=1 vector_path=1 tile_path=0 fallback_path=0 switch_changed=0");\n'
            '}\n'
        )
        output = verify(self.inputs(target="arm64_cpu"))
        self.assertTrue(output["done"], output)
        self.assert_status(output, "arm_kernel_path", "pass")
        self.assert_status(output, "gate_unset_silence", "pass")
        self.assert_status(verify(self.inputs()), "allowed_paths", "fail")

    def test_commented_marker_is_missing(self):
        output = verify(self.inputs("commented-marker.diff"))
        self.assertFalse(output["done"])
        self.assert_status(output, "activation_markers", "fail")
        self.assertIn(f"{PREFIX}: inactive (", self.get_check(output, "activation_markers")["detail"])

    def test_x86_dot_product_scope_and_activation_marker(self):
        name = "ggml/src/ggml-cpu/arch/x86/quants.c"
        source = self.checkout / name
        source.parent.mkdir(parents=True)
        source.write_text("int stock_x86_kernel;\n")
        self.git("add", name)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "x86 base")
        marker = "quantized_matmul_kernel: x86 dot active"
        source.write_text(
            'void dispatch(void) {\n'
            '    const char *gate = getenv("LLAMA_QMM_SWITCH");\n'
            '    if (gate) {\n'
            f'        GGML_LOG("{marker}");\n'
            '    }\n'
            '}\n'
        )
        inputs = self.inputs(target="x86_64_cpu", markers=[marker])
        output = verify(inputs)
        self.assertTrue(output["done"], output)
        self.assert_status(output, "x86_kernel_path", "pass")
        self.assert_status(output, "native_gate_behavior", "info")
        self.assertFalse(verify(self.inputs())["done"])
        (self.checkout / PROTECTED).write_text("int touched_protected;\n")
        self.assert_status(verify(inputs), "protected_paths", "fail")
        self.assert_status(output, "git_apply_check", "pass")

    def test_missing_marker_and_stats_field(self):
        text = self.candidate()
        stats = next(line for line in text.splitlines() if f"{PREFIX}: stats" in line)
        without_stats = "\n".join(line for line in text.splitlines() if line != stats)
        without_stats = without_stats.replace("@@ -0,0 +1,16 @@", f"@@ -0,0 +1,15 @@") + "\n"
        output = verify(self.inputs(self.patch("no-stats.diff", without_stats)))
        self.assertFalse(output["done"])
        self.assert_status(output, "activation_markers", "fail")
        field = "calls"
        partial = text.replace(stats, stats.replace(f" {field}=", " renamed_field=", 1))
        output = verify(self.inputs(self.patch("partial-stats.diff", partial)))
        self.assertFalse(output["done"])
        self.assert_status(output, "stats_fields", "fail")
        self.assertIn(field, self.get_check(output, "stats_fields")["detail"])

    def test_gate_that_enables_by_default_is_rejected(self):
        text = self.candidate().replace(GOOD_GATE, 'gate == nullptr || std::strcmp(gate, "0") != 0')
        output = verify(self.inputs(self.patch("default-on.diff", text)))
        self.assertFalse(output["done"])
        self.assert_status(output, "env_gate_default_off", "fail")

    def test_default_on_policy_requires_literal_zero_opt_out(self):
        text = self.candidate().replace(GOOD_GATE, 'gate == nullptr || std::strcmp(gate, "0") != 0')
        output = verify(self.inputs(self.patch("default-on.diff", text), activation_policy="default_on"))
        self.assertEqual(output["done"], shutil.which("g++") is not None, output)
        for name in ("env_gate_default_on", "gate_read_cached", "allowed_paths", "allocation_fallback"):
            self.assert_status(output, name, "pass")
        wrong = text.replace('gate, "0"', 'gate, "1"')
        output = verify(self.inputs(self.patch("wrong-opt-out.diff", wrong), activation_policy="default_on"))
        self.assertFalse(output["done"])
        self.assert_status(output, "env_gate_default_on", "fail")

    def test_gate_without_literal_one_is_rejected(self):
        text = self.candidate().replace('"1") == 0', '"true") == 0')
        output = verify(self.inputs(self.patch("true-gate.diff", text)))
        self.assert_status(output, "env_gate_default_off", "fail")

    def test_other_gate_name_is_rejected(self):
        output = verify(self.inputs("good.diff", env_gate="LLAMA_SOMETHING_ELSE"))
        self.assertFalse(output["done"])
        self.assert_status(output, "patch_input", "fail")

    def test_inapplicable_diff(self):
        output = verify(self.inputs("inapplicable.diff"))
        self.assertFalse(output["done"])
        self.assert_status(output, "git_apply_check", "fail")
        self.assert_status(output, "new_files_syntax", "skipped")

    def test_extra_required_marker(self):
        output = verify(self.inputs("good.diff", markers=[f"{PREFIX}: not_in_diff"]))
        self.assertFalse(output["done"])
        self.assert_status(output, "activation_markers", "fail")

    def test_high_churn_signature_is_informational(self):
        (self.checkout / EXISTING).write_text("bool fixture_copy(int expert,\n                  long bytes);\n")
        self.git("add", EXISTING)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Churn base")
        churn = (f"diff --git a/{EXISTING} b/{EXISTING}\n--- a/{EXISTING}\n+++ b/{EXISTING}\n@@ -1,2 +1,2 @@\n"
                 " bool fixture_copy(int expert,\n-                  long bytes);\n+                  long bytes, long *observed);\n")
        candidate = self.checkout / "candidate.diff"
        candidate.write_bytes(self.candidate().encode() + churn.encode())
        out = verify(self.inputs(str(candidate)))
        finding = self.get_check(out, "high_churn_signatures")
        self.assertEqual(finding["status"], "info")
        self.assertIn(f"{EXISTING}: fixture_copy", finding["detail"])
        self.assertEqual(out["done"], shutil.which("g++") is not None, out)

    def test_existing_source_change_has_no_new_file_syntax_obligation(self):
        added = self.apply_good()
        implementation = added.read_text().replace(GOOD_GATE, 'gate == nullptr || std::strcmp(gate, "0") != 0')
        added.unlink()
        tracked = self.checkout / EXISTING
        tracked.write_text(tracked.read_text() + implementation)

        output = verify(self.inputs(activation_policy="default_on"))

        self.assertTrue(output["done"], output)
        self.assert_status(output, "new_files_syntax", "info")
        self.assertFalse(any(row["stage"] == "compile" for row in output["checks"]), output)

    def test_working_tree_with_untracked_addition(self):
        self.apply_good()
        before = self.git("status", "--porcelain")
        output = verify(self.inputs())
        self.assertEqual(output["done"], shutil.which("g++") is not None, output)
        self.assert_status(output, "git_apply_check", "pass")
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_working_tree_reports_syntax_error(self):
        if not shutil.which("g++"):
            self.skipTest("g++ unavailable")
        source = self.apply_good()
        source.write_text(source.read_text() + "\nint broken = ;\n")
        output = verify(self.inputs())
        self.assertFalse(output["done"])
        self.assert_status(output, "new_files_syntax", "fail")

    def test_missing_header_skips_syntax_without_compile_evidence(self):
        source = self.apply_good()
        source.write_text('#include "cc10_fixture_missing.h"\n' + source.read_text())
        output = verify(self.inputs())
        self.assertEqual(output["done"], shutil.which("g++") is not None, output)
        syntax = self.get_check(output, "new_files_syntax")
        self.assertIn(syntax["status"], ("skipped",), output)
        self.assertEqual(syntax["stage"], "native CC execution")

    def test_working_tree_rejects_gate_without_default_off(self):
        source = self.apply_good()
        source.write_text(source.read_text().replace(GOOD_GATE, "gate == nullptr"))
        output = verify(self.inputs())
        self.assertFalse(output["done"])
        self.assert_status(output, "env_gate_default_off", "fail")

    def test_block_comment_cannot_supply_markers(self):
        source = self.apply_good()
        source.write_text("/*\n" + source.read_text() + "*/\n")
        output = verify(self.inputs())
        self.assertFalse(output["done"])
        self.assert_status(output, "activation_markers", "fail")
        self.assert_status(output, "env_gate_default_off", "fail")

    def test_hot_path_gate_must_be_cached(self):
        self.assert_status(verify(self.inputs("good.diff")), "gate_read_cached", "pass")
        text = self.candidate().replace("static const char * gate", "const char * gate")
        text = text.replace("static const bool enabled", "const bool enabled")
        plain = verify(self.inputs(self.patch("plain.diff", text)))
        self.assert_status(plain, "gate_read_cached", "fail")
        self.assertFalse(plain["done"])


if __name__ == "__main__":
    unittest.main()
