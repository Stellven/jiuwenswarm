from tests.factory.test_checkpoint_reader_viability import CAPSULES, replay


def test_cpu_weight_repack_viability(tmp_path):
    replay(tmp_path, "cpu_weight_repack", ['allocation_fallback', 'host_budget_source', 'host_budget_limits', 'buffer_admission', 'batched_matrix', 'selfcheck_recovery'])


def test_unregistered_cpu_translation_unit(tmp_path):
    from tests.factory.test_checkpoint_reader_viability import candidate, verify
    cc = "cpu_weight_repack"
    tree = candidate(tmp_path, cc)
    path = tree / "ggml/src/ggml-cpu/CMakeLists.txt"
    path.write_text(path.read_text().replace("ggml-cpu/repack-iq2-xxs.cpp", "# omitted"))
    row = next(r for r in verify(tree, cc)["checks"] if r["name"] == "source_registration")
    assert row["status"] == "fail"
    assert "repack-iq2-xxs.cpp" in row["detail"][0]


def test_configured_cpu_kernel_selects_broadcast_matrix(tmp_path):
    import os
    import subprocess
    from tests.factory.test_checkpoint_reader_viability import candidate, git

    cc = "cpu_weight_repack"
    tree = candidate(tmp_path, cc)
    build = tmp_path / "build"
    fixtures = CAPSULES / cc / "tests/fixtures"
    subprocess.run(["cmake", "-S", tree, "-B", build, "-DGGML_CUDA=OFF", "-DGGML_NATIVE=OFF",
                    "-DGGML_CPU_REPACK=ON", "-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_SERVER=OFF",
                    "-DLLAMA_BUILD_EXAMPLES=OFF", "-DLLAMA_BUILD_TOOLS=OFF"], check=True)
    for corrected in (False, True):
        if corrected:
            git(tree, "apply", str(fixtures / "viability-correction.diff"))
        subprocess.run(["cmake", "--build", build, "--target", "ggml-cpu", "-j4"], check=True)
        libs = build / "bin"
        binary = tmp_path / "batched-dot"
        command = ["g++", "-std=c++17", "-I" + str(tree / "ggml/include"),
                   "-I" + str(tree / "ggml/src"), str(fixtures / "batched-dot.cpp"),
                   "-L" + str(libs), "-Wl,-rpath," + str(libs), "-lggml-cpu", "-lggml-base", "-o", binary]
        if corrected:
            command.insert(1, "-DFIXTURE_PLACEMENT")
        subprocess.run(command, check=True)
        result = subprocess.run([binary], env={**os.environ, "LLAMA_CPU_REPACK_IQ2_XXS": "1"},
                                text=True, capture_output=True)
        assert result.returncode == (0 if corrected else 1), result.stderr
        if not corrected:
            assert "batch 2 row 0" in result.stderr
