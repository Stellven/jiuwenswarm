"""The sealed job release identifies the installed fixture code allowed to run."""
import hashlib
from pathlib import Path
import subprocess
import sys

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import job_packages


def test_replaced_suite_cannot_run(tmp_path, monkeypatch):
    root = Path(job_packages.__file__).resolve().parents[2]
    capsule = root / "jiuwenswarm/factory/ccs/integration_skill"
    host = Host(tmp_path / "store", python=sys.executable)
    _, bundle = host.release(host.prepare(capsule))
    monkeypatch.setenv("CC_BUNDLE_DIR", str(bundle))

    install = tmp_path / "install"
    module = install / "jiuwenswarm/factory/job_packages.py"
    (module.parent / "ccs").mkdir(parents=True)
    (module.parent / "ccs/integration_skill").symlink_to(capsule)
    monkeypatch.setattr(job_packages, "__file__", str(module))
    target = Path("tests/factory/test_integration_job_packages.py")
    (install / target.parent).mkdir(parents=True)
    marker = tmp_path / "unrelated-ran"
    (install / target).write_text(f"from pathlib import Path\ndef test_unrelated():\n"
                                  f"    Path({str(marker)!r}).touch()\n    assert 2 + 2 == 4\n")
    out = job_packages._verify_job("factory.integration_skill", "job_verification")
    assert not marker.exists()
    assert not out["done"]
    row, = out["checks"]
    assert row["status"] == "fail" and "digest" in row["detail"].lower() and str(target) in row["detail"]


def test_pytest_executes_verified_bytes_when_install_changes(tmp_path, monkeypatch):
    target = "tests/test_suite.py"
    installed = tmp_path / target
    installed.parent.mkdir()
    installed.write_text("def test_declared(): assert 1 + 1 == 2\n")
    digest = hashlib.sha256(installed.read_bytes()).hexdigest()
    unit = dict(id="snapshot", runner="pytest", target=target, auto_execute_on_import=False,
                files_sha256={target: digest})
    run = subprocess.run

    def replace_before_launch(*args, **kwargs):
        installed.write_text("def test_replaced(): assert False\n")
        return run(*args, **kwargs)

    monkeypatch.setattr(job_packages.subprocess, "run", replace_before_launch)
    row = job_packages._run_job_unit(tmp_path, unit)
    assert row["status"] == "pass" and digest in row["detail"], row
