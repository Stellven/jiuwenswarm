"""Compiled v2 receipts must agree with the Lab recipe and the archived ELF files."""
import hashlib
import io
import json
import struct
import tarfile

import pytest

from jiuwenswarm.factory import lab_packaging, release
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_compiled_abi import CompiledRuntimeError, validate_compiled_runtime
from jiuwenswarm.factory.lab_mailbox import Mailbox, request_id_for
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


@pytest.mark.parametrize("profile", ["x86-64-cpu", "cpu-linux"])
def test_cpu_recipe_alias_emits_the_admitting_lab_profile(tmp_path, monkeypatch, profile):
    from test_lab_release import oci_layout

    archive, builder_receipt, _, _, path = _delivery(tmp_path, legacy=True, executable_machine=62, library_machine=62)
    recipe = assembly_recipe_definition("llama-cpu-runtime")
    builder_receipt.update(target="x86-64-cpu", target_platform="linux/amd64")
    validate_compiled_runtime(archive, builder_receipt, recipe, profile, path)

    def export(context, directory, platform_name, *, reproducible):
        assert platform_name == "linux/amd64"
        assert f'LABEL campaign.target.profile="{profile}"' in (context / "Dockerfile").read_text()
        executable = context / "rootfs" / "opt" / "llamacpp" / "llama-server"
        oci_layout(directory, executable=executable.read_bytes(), arch="amd64", base_layer=True)

    monkeypatch.setattr(lab_packaging, "build_oci_layout", export)
    built = lab_packaging.build_oci_image_from_archive(
        archive_path=path, verified_archive=archive, resolved_recipe=recipe, output_dir=tmp_path / "oci", target_profile=profile,
    )
    assert recipe["spec"]["requires"]["profile"] == "cpu-linux"
    assert built["engine_section"]["requires"]["profile"] == profile
    document, digest = release.make(engine=built["engine_section"])
    mailbox = Mailbox(tmp_path / "mailbox")
    for sha, source in built["sources"].items():
        mailbox.blobs.put_file(source, sha)
    request_id = request_id_for("task", "package", "cpu-recipe")
    mailbox.open_request(request_id, dict(package_id="package", contract={"sha256": "c" * 64},
                                          release={"document": document, "digest": digest}))
    mailbox.post(request_id, "factory", "request")
    admitted = LabAgent(mailbox, profile=profile).admit(request_id)
    assert admitted["decision"] == "admitted", admitted["problems"]
    assert admitted["executable_sha256"] == archive["executable"]["sha256"]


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


def _bluezone_delivery(tmp_path, cuda):
    recipe = assembly_recipe_definition("llama-bluezone-native-runtime")
    archive, receipt, _, _, path = _delivery(
        tmp_path, executable_machine=62, library_machine=62,
        manifest_changes={
            "base_image": recipe["spec"]["runtime_base"], "platform": "linux/amd64",
            "target": "bluezone-sm89", "sm": "89", "cuda": cuda,
        },
    )
    return archive, dict(receipt, target="bluezone-sm89", target_platform="linux/amd64"), recipe, path


@pytest.mark.parametrize(("archive_cuda", "receipt_cuda"), [("13.2", "13.2.51"), ("13.2.51", "13.2")])
def test_native_bluezone_recipe_checks_cuda_series_without_changing_legacy_abi(tmp_path, archive_cuda, receipt_cuda):
    archive, receipt, recipe, path = _bluezone_delivery(tmp_path, archive_cuda)
    receipt["cuda"] = receipt_cuda
    validate_compiled_runtime(archive, receipt, recipe, "bluezone-sm89", path)

    legacy = {
        "ref": "legacy-bluezone",
        "spec": {**recipe["spec"], "requires": {"profile": "bluezone-sm89", "cuda": "12.8", "sm": "89"}},
    }
    with pytest.raises(CompiledRuntimeError) as failure:
        validate_compiled_runtime(archive, receipt, legacy, "bluezone-sm89", path)
    assert failure.value.details == {"field": "archive.manifest.cuda", "expected": "12.8", "observed": archive_cuda}


@pytest.mark.parametrize("receipt_cuda", ["12.8", "13.2.52"])
def test_native_bluezone_recipe_rejects_incompatible_cuda_metadata(tmp_path, receipt_cuda):
    archive, receipt, recipe, path = _bluezone_delivery(tmp_path, "13.2.51")
    with pytest.raises(CompiledRuntimeError) as failure:
        validate_compiled_runtime(archive, dict(receipt, cuda=receipt_cuda), recipe, "bluezone-sm89", path)
    assert (failure.value.code, failure.value.field) == ("compiled_abi_mismatch", "builder_receipt.cuda")


def test_bluezone_assembly_labels_the_native_transport_without_legacy_cuda(tmp_path, monkeypatch):
    from test_lab_release import oci_layout

    archive, receipt, recipe, path = _bluezone_delivery(tmp_path, "13.2.51")
    validate_compiled_runtime(archive, receipt, recipe, "bluezone-sm89", path)

    def export(context, directory, platform_name, *, reproducible):
        assert platform_name == "linux/amd64"
        dockerfile = (context / "Dockerfile").read_text()
        assert 'LABEL factory.assembly.execution_mode="native_x86_64"' in dockerfile
        assert 'LABEL factory.assembly.native_cuda_series="13.2"' in dockerfile
        assert "factory.target.cuda" not in dockerfile
        executable = context / "rootfs" / "opt" / "llamacpp" / "llama-server"
        oci_layout(directory, executable=executable.read_bytes(), arch="amd64", base_layer=True)

    monkeypatch.setattr(lab_packaging, "build_oci_layout", export)
    built = lab_packaging.build_oci_image_from_archive(
        archive_path=path, verified_archive=archive, resolved_recipe=recipe,
        output_dir=tmp_path / "oci", target_profile="bluezone-sm89",
    )
    assert built["runtime_base"] == assembly_recipe_definition("llama-cpu-runtime")["spec"]["runtime_base"]
    assert built["engine_section"]["requires"] == {
        "profile": "bluezone-sm89", "sm": "89", "execution_mode": "native_x86_64", "native_cuda_series": "13.2",
    }
    document, _ = release.make(engine=built["engine_section"])
    assert not release.problems_of(document)
