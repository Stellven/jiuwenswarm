"""Check compiled archive and Builder receipt bindings before Lab image assembly."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
import struct
import tarfile

from .targets import PROFILES


_ELF_MACHINES = {"amd64": 62, "arm64": 183}
_SOURCE_FIELDS = ("commit", "tree")
BLUEZONE_NATIVE_RECIPE = "llama-bluezone-native-runtime"
BLUEZONE_NATIVE_CUDA_SERIES = "13.2"


class CompiledRuntimeError(ValueError):
    def __init__(self, code: str, field: str, expected: object, observed: object):
        super().__init__(f"{field} requires {expected!r}, received {observed!r}")
        self.code = code
        self.field = field
        self.details = {"field": field, "expected": expected, "observed": observed}


def _check_present(document: dict, key: str, expected: object, *, field: str, code: str) -> None:
    if key in document and document[key] != expected:
        raise CompiledRuntimeError(code, f"{field}.{key}", expected, document[key])


def compiled_profile_name(value):
    # The Lab CPU recipe predates the Builder's x86-64-cpu profile name.
    return "x86-64-cpu" if value == "cpu-linux" else value


def _check_target(document: dict, key: str, target: str, *, field: str) -> None:
    if key in document and compiled_profile_name(document[key]) != compiled_profile_name(target):
        raise CompiledRuntimeError("compiled_abi_mismatch", f"{field}.{key}", target, document[key])


def _check_archive_elf(path: str | Path, verified_archive: dict, arch: str) -> None:
    executable = verified_archive["executable"]["path"]
    libraries = {entry["path"] for entry in verified_archive["files"]
                 if re.search(r"\.so(?:\.|$)", PurePosixPath(entry["path"]).name)}
    members = libraries | {executable}
    remaining = members.copy()
    try:
        with tarfile.open(Path(path).expanduser().resolve(), mode="r:*") as archive:
            for member in archive:
                name = PurePosixPath(member.name).as_posix()
                if name not in members:
                    continue
                field = f"archive.{name}"
                if name not in remaining or not member.isfile():
                    raise CompiledRuntimeError("invalid_compiled_archive", field, "one regular member", "invalid member")
                with archive.extractfile(member) as stream:
                    header = stream.read(64)
                if (len(header) < 64 or header[:7] != b"\x7fELF\x02\x01\x01"
                        or struct.unpack_from("<H", header, 52)[0] != 64):
                    raise CompiledRuntimeError("compiled_abi_mismatch", field, "little-endian ELF64", "invalid header")
                elf_type, elf_machine, version = struct.unpack_from("<HHI", header, 16)
                if elf_machine != _ELF_MACHINES[arch]:
                    raise CompiledRuntimeError("compiled_abi_mismatch", f"{field}.e_machine",
                                               _ELF_MACHINES[arch], elf_machine)
                executable_types = (2, 3) if name == executable else (3,)
                if elf_type not in executable_types or version != 1:
                    raise CompiledRuntimeError("compiled_abi_mismatch", field,
                                               "current executable or shared-library ELF", [elf_type, version])
                remaining.remove(name)
    except (OSError, tarfile.TarError) as exc:
        raise CompiledRuntimeError("invalid_compiled_archive", "archive", "readable tar", str(exc)) from exc
    if remaining:
        raise CompiledRuntimeError("missing_archive_member", "archive", "verified ELF members", sorted(remaining))


def validate_compiled_runtime(
    verified_archive: dict, builder_receipt: dict, resolved_recipe: dict, target_profile: str, archive_path: str | Path,
) -> None:
    """Validate a digest-verified archive against its Builder receipt and Lab runtime recipe."""
    spec = resolved_recipe["spec"]
    platform = spec.get("platform")
    arch = platform.get("architecture") if isinstance(platform, dict) else None
    if not isinstance(arch, str) or arch not in _ELF_MACHINES or platform.get("os") != "linux":
        raise CompiledRuntimeError("compiled_abi_mismatch", "recipe.platform", "linux/arm64 or linux/amd64", platform)
    selected_platform = f"linux/{arch}"
    known = PROFILES.get(target_profile, {})
    if compiled_profile_name(target_profile) == "x86-64-cpu":
        known = {"architecture": "amd64"}
    if known.get("architecture", arch) != arch:
        raise CompiledRuntimeError("compiled_abi_mismatch", "recipe.platform.architecture", known["architecture"], arch)
    requires = spec.get("requires", {})
    if not isinstance(requires, dict):
        raise CompiledRuntimeError("compiled_abi_mismatch", "recipe.requires", "object", requires)
    _check_target(requires, "profile", target_profile, field="recipe.requires")
    native_bluezone = resolved_recipe.get("ref") == BLUEZONE_NATIVE_RECIPE
    if native_bluezone:
        if target_profile != "bluezone-sm89":
            raise CompiledRuntimeError("compiled_abi_mismatch", "recipe.target", "bluezone-sm89", target_profile)
        native_requirements = {
            "profile": "bluezone-sm89", "sm": "89", "execution_mode": "native_x86_64",
            "native_cuda_series": BLUEZONE_NATIVE_CUDA_SERIES, "cuda": None,
        }
        for key, expected in native_requirements.items():
            if requires.get(key) != expected:
                raise CompiledRuntimeError("compiled_abi_mismatch", f"recipe.requires.{key}", expected, requires.get(key))
    for key in ("sm", "cuda"):
        if key in known:
            _check_present(requires, key, known[key], field="recipe.requires", code="compiled_abi_mismatch")

    manifest = verified_archive["manifest"]
    _check_target(manifest, "target", target_profile, field="archive.manifest")
    _check_present(manifest, "platform", selected_platform, field="archive.manifest", code="compiled_abi_mismatch")
    runtime_base = spec.get("runtime_base")
    _check_present(manifest, "base_image", runtime_base, field="archive.manifest", code="runtime_base_mismatch")

    conflict = "builder_receipt_mismatch"
    if not isinstance(builder_receipt, dict):
        raise CompiledRuntimeError(conflict, "builder_receipt", "object", type(builder_receipt).__name__)
    _check_target(builder_receipt, "target", target_profile, field="builder_receipt")
    for key in ("platform", "target_platform"):
        _check_present(builder_receipt, key, selected_platform, field="builder_receipt", code="compiled_abi_mismatch")
    for key in ("sm", "cuda"):
        if key == "cuda" and native_bluezone:
            continue
        if expected := requires.get(key) or known.get(key):
            _check_present(manifest, key, expected, field="archive.manifest", code="compiled_abi_mismatch")
            _check_present(builder_receipt, key, expected, field="builder_receipt", code="compiled_abi_mismatch")
    if native_bluezone:
        series = re.escape(BLUEZONE_NATIVE_CUDA_SERIES)
        for name, document in (("archive.manifest", manifest), ("builder_receipt", builder_receipt)):
            if "cuda" in document and (
                not isinstance(document["cuda"], str) or not re.fullmatch(series + r"(?:\.\d+)?", document["cuda"])
            ):
                raise CompiledRuntimeError(
                    "compiled_abi_mismatch", f"{name}.cuda", BLUEZONE_NATIVE_CUDA_SERIES + " series", document["cuda"],
                )
        archive_cuda, receipt_cuda = manifest.get("cuda"), builder_receipt.get("cuda")
        if all(value and value != BLUEZONE_NATIVE_CUDA_SERIES for value in (archive_cuda, receipt_cuda)):
            _check_present(builder_receipt, "cuda", archive_cuda, field="builder_receipt", code="compiled_abi_mismatch")
    _check_present(builder_receipt, "delivery", "native", field="builder_receipt", code=conflict)
    _check_present(builder_receipt, "base_image", runtime_base, field="builder_receipt", code="runtime_base_mismatch")

    archive_sha = verified_archive["archive_sha256"]
    compiled = builder_receipt.get("compiled_engine")
    # Builder emits this archive descriptor. Older Lab senders used a flat archive digest.
    if "compiled_engine" in builder_receipt:
        observed_sha = compiled.get("sha256") if isinstance(compiled, dict) else None
        if observed_sha != archive_sha:
            raise CompiledRuntimeError(conflict, "builder_receipt.compiled_engine.sha256", archive_sha, observed_sha)
        _check_present(compiled, "size", verified_archive["archive_size"], field="builder_receipt.compiled_engine", code=conflict)
    if "archive_sha256" in builder_receipt or "compiled_engine" not in builder_receipt:
        if builder_receipt.get("archive_sha256") != archive_sha:
            raise CompiledRuntimeError(conflict, "builder_receipt.archive_sha256", archive_sha,
                                       builder_receipt.get("archive_sha256"))

    executable_sha = verified_archive["executable"]["sha256"]
    _check_present(builder_receipt, "executable_sha256", executable_sha, field="builder_receipt", code=conflict)
    if "executable" in builder_receipt:
        reference = builder_receipt["executable"]
        observed_sha = reference.get("sha256") if isinstance(reference, dict) else None
        if observed_sha != executable_sha:
            raise CompiledRuntimeError(conflict, "builder_receipt.executable.sha256", executable_sha, observed_sha)

    source = manifest.get("source")
    if "source" in manifest and (not isinstance(source, dict) or any(
        not isinstance(source.get(key), str) or not re.fullmatch(r"[0-9a-f]{40}", source[key]) for key in _SOURCE_FIELDS
    )):
        raise CompiledRuntimeError("invalid_compiled_engine_manifest", "archive.manifest.source", "full commit and tree", source)
    if "source" in builder_receipt:
        receipt_source = builder_receipt["source"]
        if not isinstance(receipt_source, dict) or source is None:
            raise CompiledRuntimeError(conflict, "builder_receipt.source", source, receipt_source)
        for key in _SOURCE_FIELDS:
            if receipt_source.get(key) != source[key]:
                raise CompiledRuntimeError(conflict, f"builder_receipt.source.{key}", source[key], receipt_source.get(key))
    for key in _SOURCE_FIELDS:
        _check_present(builder_receipt, f"source_{key}", (source or {}).get(key), field="builder_receipt", code=conflict)

    _check_archive_elf(archive_path, verified_archive, arch)
