import json
import os
import subprocess
import sys

import pytest

from deploy.lab_agent import lab_loop_manager as gateway


@pytest.fixture
def release_checkout(tmp_path, monkeypatch):
    manager_file = tmp_path / "deploy/lab_agent/lab_loop_manager.py"
    factory_file = tmp_path / "jiuwenswarm/factory/release.py"
    for source in (manager_file, factory_file):
        source.parent.mkdir(parents=True)
        source.write_text("# Pinned source\n")
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Lab test", "-c", "user.email=lab@example.test",
         "commit", "--quiet", "-m", "Lab release fixture"],
        cwd=tmp_path, check=True,
    )
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    monkeypatch.setattr(gateway, "__file__", str(manager_file))
    monkeypatch.setattr(gateway.release_mod, "__file__", str(factory_file))
    return tmp_path, commit


def test_check_release_before_opening_manager_state(release_checkout, monkeypatch, capsys):
    _, commit = release_checkout

    def unexpected_manager(*args):
        pytest.fail("Preflight must not open Manager state")

    monkeypatch.setattr(gateway, "NSparkLabManager", unexpected_manager)
    monkeypatch.setattr(sys, "argv", ["manager", "--release-commit", commit, "--check-release"])
    assert gateway.main() == 0
    assert json.loads(capsys.readouterr().out) == {"release_commit": commit}


def test_stale_release_fails_before_opening_manager_state(release_checkout, monkeypatch, capsys):
    def unexpected_manager(*args):
        pytest.fail("A stale checkout must not start the Manager")

    monkeypatch.setattr(gateway, "NSparkLabManager", unexpected_manager)
    monkeypatch.setattr(sys, "argv", ["manager", "--release-commit", "0" * 40])
    with pytest.raises(SystemExit) as result:
        gateway.main()
    assert result.value.code == 2
    assert "Manager release mismatch" in capsys.readouterr().err


@pytest.mark.parametrize("changed_path", ["jiuwenswarm/factory/release.py", "extra.py"])
def test_rejects_dirty_checkout(release_checkout, changed_path):
    root, commit = release_checkout
    (root / changed_path).write_text("# Uncommitted source\n")
    with pytest.raises(ValueError, match="uncommitted changes"):
        gateway._verify_release(commit)


def test_rejects_factory_import_from_another_checkout(release_checkout, monkeypatch):
    root, commit = release_checkout
    monkeypatch.setattr(gateway.release_mod, "__file__", str(root / "previous/factory/release.py"))
    with pytest.raises(ValueError, match="same release checkout"):
        gateway._verify_release(commit)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("commit", ["a" * 40, None])
def test_version_is_available_without_target_probes(method, commit):
    handler_type = gateway.make_handler(None, release_commit=commit)
    handler = handler_type.__new__(handler_type)
    handler.path = "/v1/version"
    responses = []
    handler._send_json = lambda status, payload: responses.append((status, payload))
    handler._dispatch(method)
    assert responses == [(200, {"release_commit": commit, "pid": os.getpid()})]
