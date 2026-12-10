"""Verify v2 contract pins across the Factory sender's canonical HTTP transport."""

import hashlib
import json

import pytest

from jiuwenswarm.factory.contract import CONTRACTS
from jiuwenswarm.factory.lab_mailbox import canonical
from jiuwenswarm.factory.lab_packaging import validate_lab_package_v2


def _from_wire(document, digest, contract_id):
    unsigned = {
        "schema": "factory.lab-package/2",
        "origin": {"run_id": "run", "task_id": "task", "node_id": "node", "candidate_id": "candidate"},
        "contract": {"id": contract_id, "sha256": digest, "document": document},
        "compiled_engine": {
            "archive": {"sha256": "a" * 64, "size": 1},
            "builder_receipt": {"sha256": "b" * 64, "size": 1},
        },
        "lab_task": {
            "lab_task_id": "lab-task",
            "purpose": "verify",
            "lab_profile": "spark-gb10",
            "assembly_recipe": {"ref": "llama-spark-runtime", "sha256": "c" * 64},
            "model": {"pack_manifest_sha256": "d" * 64, "pack_manifest_size": 1},
            "arm": {"id": "candidate", "args": [], "env": {}},
            "tests": [{"id": "smoke", "profiled": False, "repeats": 1,
                       "workload": {"ref": "w", "sha256": "e" * 64},
                       "benchmark": {"ref": "b", "sha256": "f" * 64}}],
            "extensions": {},
        },
    }
    package_id = "labpkg-" + hashlib.sha256(canonical(unsigned).encode()).hexdigest()
    return json.loads(canonical(dict(unsigned, package_id=package_id)))


def _spark_contract_paths():
    paths = []
    for path in sorted(CONTRACTS.glob("*.json")):
        document = json.loads(path.read_bytes())
        if document.get("schema") == "factory.contract/2" and document["target"]["profile"] == "spark-gb10":
            paths.append(path)
    return paths


@pytest.mark.parametrize("path", _spark_contract_paths(), ids=lambda path: path.stem)
def test_preserves_registered_contract_file_pin_after_canonical_transport(path):
    raw = path.read_bytes()
    document = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()
    package = _from_wire(document, digest, document["contract_id"])

    admitted = validate_lab_package_v2(package)
    assert admitted["contract"] == {"id": document["contract_id"], "sha256": digest, "document": document}

    document["title"] = "Changed content with a freshly sealed package ID"
    tampered = _from_wire(document, digest, document["contract_id"])
    with pytest.raises(ValueError, match=r"contract\.sha256 .* does not match contract\.document"):
        validate_lab_package_v2(tampered)


def test_accepts_contract_object_sealed_by_canonical_digest():
    document = {"title": "External contract ☃", "contract_id": "external", "settings": {"z": 1, "a": 2}}
    digest = hashlib.sha256(canonical(document).encode()).hexdigest()
    assert validate_lab_package_v2(_from_wire(document, digest, "external"))["contract"]["document"] == document


def test_external_original_byte_pin_requires_exact_snapshot():
    raw = b'{ "title": "External contract",\n  "contract_id": "external" }\n'
    document = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()

    with pytest.raises(ValueError, match="provide the exact contract snapshot"):
        validate_lab_package_v2(_from_wire(document, digest, "external"))
    assert validate_lab_package_v2(_from_wire(raw.decode(), digest, "external"))["contract"]["document"] == document
