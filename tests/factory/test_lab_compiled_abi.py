"""Compiled v2 receipts must agree with the Lab recipe and the archived ELF files."""
import hashlib
import io
import json
import struct
import tarfile

import pytest

from jiuwenswarm.factory.lab_compiled_abi import CompiledRuntimeError, validate_compiled_runtime
from jiuwenswarm.factory.lab_packaging import assembly_recipe_definition, verify_compiled_engine_archive


def _elf(machine=183):
    identification = b"\x7fELF\x02\x01\x01" + bytes(9)
    return struct.pack("<16sHHIQQQIHHHHHH", identification, 3, machine, 1, 0, 0, 0, 0, 64, 0, 0, 0, 0, 0)


def _delivery(tmp_path, *, manifest_changes=None, executable_machine=183, library_machine=183, legacy=False):
    recipe = assembly_recipe_definition("llama-spark-runtime")
    executable = "bin/llama-server"
    library = "bin/libggml.so.1"
    runtime_files = {executable: _elf(executable_machine), library: _elf(library_machine)}
    source = {"commit": "a" * 40, "tree": "b" * 40}
    manifest = {
        "schema": "factory.compiled-engine/1",
        "executable": "llama-server",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in runtime_files.items()},
    }
    if not legacy:
        manifest.update(platform="linux/arm64", target="spark-gb10", sm="121", source=source,
                        base_image=recipe["spec"]["runtime_base"])
    manifest.update(manifest_changes or {})
    archive_path = tmp_path / "compiled.tar"
    with tarfile.open(archive_path, "w") as archive:
        for name, data in {**runtime_files, "manifest.json": json.dumps(manifest).encode()}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    verified = verify_compiled_engine_archive(archive_path, expected_sha256=archive_sha,
                                               expected_size=archive_path.stat().st_size)
    receipt = {
        "delivery": "native",
        "target": "spark-gb10",
        "compiled_engine": {"artifact_id": "attempt:compiled-engine", "sha256": archive_sha},
        "executable": {"path": "/builder/llama-server", "sha256": manifest["files"][executable]},
    }
    if legacy:
        receipt = {"schema": "factory.builder-receipt/1", "archive_sha256": archive_sha, "target_platform": "linux/arm64"}
    return verified, receipt, recipe, "spark-gb10", archive_path


@pytest.mark.parametrize("legacy", [False, True])
def test_accepts_builder_archive_and_legacy_receipt(tmp_path, legacy):
    validate_compiled_runtime(*_delivery(tmp_path, legacy=legacy))


@pytest.mark.parametrize(("changes", "code", "field"), [
    ({"platform": "linux/amd64"}, "compiled_abi_mismatch", "archive.manifest.platform"),
    ({"target": "jetson-orin"}, "compiled_abi_mismatch", "archive.manifest.target"),
    ({"sm": "87"}, "compiled_abi_mismatch", "archive.manifest.sm"),
    ({"base_image": "runtime:latest"}, "runtime_base_mismatch", "archive.manifest.base_image"),
])
def test_rejects_conflicting_archive_metadata(tmp_path, changes, code, field):
    with pytest.raises(CompiledRuntimeError) as failure:
        validate_compiled_runtime(*_delivery(tmp_path, manifest_changes=changes))
    assert (failure.value.code, failure.value.field) == (code, field)


@pytest.mark.parametrize(("changes", "field"), [
    ({"target_platform": "linux/amd64"}, "builder_receipt.target_platform"),
    ({"compiled_engine": {"sha256": "0" * 64}}, "builder_receipt.compiled_engine.sha256"),
    ({"executable": {"sha256": "0" * 64}}, "builder_receipt.executable.sha256"),
    ({"source": {"commit": "0" * 40, "tree": "b" * 40}}, "builder_receipt.source.commit"),
])
def test_rejects_conflicting_builder_receipt(tmp_path, changes, field):
    archive, receipt, recipe, profile, path = _delivery(tmp_path)
    receipt.update(changes)
    with pytest.raises(CompiledRuntimeError) as failure:
        validate_compiled_runtime(archive, receipt, recipe, profile, path)
    assert failure.value.field == field


@pytest.mark.parametrize(("machines", "field"), [
    ({"executable_machine": 62}, "archive.bin/llama-server.e_machine"),
    ({"library_machine": 62}, "archive.bin/libggml.so.1.e_machine"),
])
def test_checks_actual_elf_architecture_including_libraries(tmp_path, machines, field):
    with pytest.raises(CompiledRuntimeError) as failure:
        validate_compiled_runtime(*_delivery(tmp_path, **machines))
    assert (failure.value.code, failure.value.field) == ("compiled_abi_mismatch", field)
