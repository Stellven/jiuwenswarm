"""Wave 1a Stage-0 performance, cache-isolation, overlay-integrity, and scrubbing regressions."""
from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / "system-ontology"
TOOLS_DIR = ONTO_ROOT / "tools"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import so_advisor  # type: ignore[import-not-found]
import so_catalog  # type: ignore[import-not-found]
import so_check  # type: ignore[import-not-found]
import so_extract  # type: ignore[import-not-found]
import so_lower  # type: ignore[import-not-found]
import so_security  # type: ignore[import-not-found]
import so_stage0  # type: ignore[import-not-found]

from jiuwenswarm.factory import stage0 as s0_mod

CASE3_SMOKE = (
    "Build a reproducible linux/arm64 llama.cpp engine candidate from the pinned source for the MiMo-V2.6-Flash-MOPD MXFP4 "
    "baseline on DGX Spark. Ship the identified engine and receipts. Use one bounded build with existing defaults and one version "
    "probe on the delivered image. No source edits, 1 GiB cgroup peak memory probe."
)


def test_stage0_catalog_cache_isolation_and_invalidation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catalog cache skips redundant Workspace loads, isolates mutations, and invalidates on .yaml/.YAML edits."""
    onto_copy = tmp_path / "onto_copy"
    for sub in ("ontology", "examples"):
        shutil.copytree(ONTO_ROOT / sub, onto_copy / sub)

    ws_calls = 0
    orig_ws = so_check.Workspace

    def counting_ws(*args, **kwargs):
        nonlocal ws_calls
        ws_calls += 1
        return orig_ws(*args, **kwargs)

    monkeypatch.setattr(so_check, "Workspace", counting_ws)

    cat1 = so_catalog.build_catalog_index(onto_copy)
    assert ws_calls == 1
    orig_title = cat1["targets"][0]["title"]
    first_tid = cat1["targets"][0]["id"]

    # Mutate returned catalog & Workspace (including in-place so_check.check_spec mutation).
    cat1["targets"][0]["title"] = "MUTATED_TITLE"
    cat1["targets"][0]["doc"]["title"] = "MUTATED_DOC"
    cat1["workspace"].objects[first_tid]["title"] = "MUTATED_WS"
    so_check.check_spec(cat1["workspace"], cat1["workspace"].objects[first_tid])

    cat2 = so_catalog.build_catalog_index(onto_copy)
    assert ws_calls == 1
    assert cat2["targets"][0]["title"] == orig_title
    assert cat2["targets"][0]["doc"]["title"] == orig_title
    assert cat2["workspace"].objects[first_tid]["title"] == orig_title

    # Editing a lowercase .yaml file inside the temp ontology invalidates cache immediately.
    spec_file = cat2["workspace"].files[first_tid]
    raw_yaml = spec_file.read_text(encoding="utf-8")
    spec_file.write_text(raw_yaml + "\n# cache-bust-edit-token\n", encoding="utf-8", newline="\n")
    cat3 = so_catalog.build_catalog_index(onto_copy)
    assert ws_calls == 2
    assert cat3["targets_by_id"][first_tid]["id"] == first_tid

    # Adding and modifying an uppercase .YAML file also invalidates the cache (Windows case-insensitivity parity).
    upper_yaml = onto_copy / "examples" / "specs" / "UPPER_CACHE_TEST.YAML"
    upper_yaml.write_text("# initial uppercase yaml\n", encoding="utf-8", newline="\n")
    so_catalog.build_catalog_index(onto_copy)
    assert ws_calls == 3

    upper_yaml.write_text("# modified uppercase yaml entry\n", encoding="utf-8", newline="\n")
    so_catalog.build_catalog_index(onto_copy)
    assert ws_calls == 4


def test_stage0_confirm_lock_avoids_redundant_workspace_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """confirm(lock=True) threads base Workspace, emits overlay_sha256, and avoids aliased record dicts."""
    ws_calls = 0
    orig_ws = so_check.Workspace

    def counting_ws(*args, **kwargs):
        nonlocal ws_calls
        ws_calls += 1
        return orig_ws(*args, **kwargs)

    monkeypatch.setattr(so_check, "Workspace", counting_ws)
    store = s0_mod.Stage0SessionStore(tmp_path / "runs", ontology_dir=ONTO_ROOT)

    # Warm confirm(lock=True) after create_plan: only 1 Workspace (the freshly materialized overlay).
    rec_warm = store.create_plan({"text": CASE3_SMOKE, "slug": "ws-warm-smoke"})
    ws_calls = 0
    locked_warm = store.confirm(rec_warm["id"], {"lock": True})
    assert locked_warm["locked"] is True and locked_warm["overlay_check"]["ok"] is True
    assert ws_calls == 1
    assert isinstance(locked_warm["digests"].get("overlay_sha256"), str)
    assert len(locked_warm["digests"]["overlay_sha256"]) == 64
    assert locked_warm["digests"] is not locked_warm["stage0_plan"]["digests"]
    assert locked_warm["overlay_check"] is not locked_warm["stage0_plan"]["overlay_check"]

    # Cold confirm(lock=True) triggered via public identity token change (no private cache poke):
    # at most 2 Workspaces (1 base + 1 overlay, never 3).
    rec_cold = store.create_plan({"text": CASE3_SMOKE, "slug": "ws-cold-smoke"})
    monkeypatch.setenv("USERNAME", "stage0_cold_bust_user_91")
    ws_calls = 0
    locked_cold = store.confirm(rec_cold["id"], {"lock": True})
    assert locked_cold["locked"] is True and locked_cold["overlay_check"]["ok"] is True
    assert ws_calls == 2


def test_stage0_overlay_reuse_multidoc_strip_and_fail_closed_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compile handoff verifies full-tree overlay_sha256, rejects links/junctions, and safely rebuilds legacy records."""
    store = s0_mod.Stage0SessionStore(tmp_path / "runs", ontology_dir=ONTO_ROOT)
    rec = store.create_plan({"text": CASE3_SMOKE, "slug": "reuse-smoke"})
    locked = store.confirm(rec["id"], {"lock": True})
    sid = rec["id"]
    sdir = tmp_path / "runs" / "_stage0" / sid
    locked_dir = sdir / "locked"
    locked_overlay = (locked_dir / "overlay").resolve()
    schema_before = (ONTO_ROOT / "ontology" / "schema.yaml").read_bytes()

    mat_calls = 0
    orig_mat = so_stage0.materialize_overlay

    def counting_mat(*args, **kwargs):
        nonlocal mat_calls
        mat_calls += 1
        return orig_mat(*args, **kwargs)

    monkeypatch.setattr(so_stage0, "materialize_overlay", counting_mat)

    run_reuse = tmp_path / "run_reuse"
    handoff = store.prepare_compile_handoff(sid, run_reuse)
    assert mat_calls == 0
    assert handoff["overlay_dir"] == locked_overlay
    assert not (run_reuse / "stage0" / "overlay").exists()
    assert (run_reuse / "stage0" / "summary.json").is_file()
    assert (ONTO_ROOT / "ontology" / "schema.yaml").read_bytes() == schema_before

    # Tampering with locked/overlay target spec must fail closed (never silently re-materialize).
    ov_target = so_lower.overlay_target_path(locked_overlay, locked["digests"]["spec_id"])
    orig_target_text = ov_target.read_text(encoding="utf-8")
    ov_target.write_text(orig_target_text + "\n# tampered\n", encoding="utf-8", newline="\n")
    with pytest.raises(s0_mod.Stage0GateError, match="target"):
        store.prepare_compile_handoff(sid, tmp_path / "run_tamper_target")
    assert mat_calls == 0
    ov_target.write_text(orig_target_text, encoding="utf-8", newline="\n")

    # Tampering with locked/overlay/compiler/intent_compile.py must fail closed via overlay_sha256.
    ov_compiler = locked_overlay / "compiler" / "intent_compile.py"
    orig_compiler_bytes = ov_compiler.read_bytes()
    ov_compiler.write_bytes(orig_compiler_bytes + b"\n# tampered compiler\n")
    try:
        with pytest.raises(s0_mod.Stage0GateError, match="tree digest mismatch"):
            store.prepare_compile_handoff(sid, tmp_path / "run_tamper_compiler")
        assert mat_calls == 0
    finally:
        ov_compiler.write_bytes(orig_compiler_bytes)

    # Planting an extra YAML file inside locked/overlay/examples/specs/ must fail closed via overlay_sha256.
    planted_yaml = locked_overlay / "examples" / "specs" / "planted.yaml"
    planted_yaml.write_text("# planted\n", encoding="utf-8", newline="\n")
    try:
        with pytest.raises(s0_mod.Stage0GateError, match="tree digest mismatch"):
            store.prepare_compile_handoff(sid, tmp_path / "run_planted_yaml")
        assert mat_calls == 0
    finally:
        planted_yaml.unlink(missing_ok=True)

    # Missing required subdirectory inside locked/overlay must fail closed.
    onto_sub = locked_overlay / "ontology"
    moved_sub = tmp_path / "moved_ontology"
    onto_sub.rename(moved_sub)
    try:
        with pytest.raises(s0_mod.Stage0GateError, match="missing required directory"):
            store.prepare_compile_handoff(sid, tmp_path / "run_tamper_dir")
    finally:
        moved_sub.rename(onto_sub)

    # Sibling redirect inside locked/ (ov != locked_root / "overlay") must fail closed.
    sibling_dir = locked_dir / "overlay_evil"
    sibling_dir.mkdir()
    orig_resolve = Path.resolve
    try:
        def redirect_to_sibling(self: Path, strict: bool = False) -> Path:
            res = orig_resolve(self, strict=strict)
            if res == locked_overlay:
                return orig_resolve(sibling_dir, strict=strict)
            return res

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", redirect_to_sibling)
            with pytest.raises(s0_mod.Stage0GateError, match="directory is invalid"):
                store.prepare_compile_handoff(sid, tmp_path / "run_sibling_redirect")
        assert mat_calls == 0
    finally:
        sibling_dir.rmdir()

    # Mocked NTFS junction on locked/overlay, locked/overlay/compiler, and a nested subdir must fail closed.
    orig_is_junction = getattr(Path, "is_junction", None)
    compiler_sub = locked_overlay / "compiler"
    nested_dir = locked_overlay / "examples" / "specs" / "nested_j"
    nested_dir.mkdir()
    try:
        for bad_target in (locked_dir / "overlay", compiler_sub, nested_dir):
            bad_resolved = orig_resolve(bad_target)

            def fake_is_junction(self: Path, _target: Path = bad_resolved) -> bool:
                if orig_resolve(self) == _target:
                    return True
                return bool(orig_is_junction(self)) if orig_is_junction is not None else False

            with monkeypatch.context() as mp:
                mp.setattr(Path, "is_junction", fake_is_junction, raising=False)
                with pytest.raises(s0_mod.Stage0GateError):
                    store.prepare_compile_handoff(sid, tmp_path / f"run_junc_{bad_target.name}")
            assert mat_calls == 0
    finally:
        nested_dir.rmdir()

    # Real symlink inside locked/overlay must also fail closed when OS allows creating symlinks.
    real_link = locked_overlay / "examples" / "specs" / "evil_link.yaml"
    outside_file = tmp_path / "outside.yaml"
    outside_file.write_text("# outside\n", encoding="utf-8", newline="\n")
    try:
        os.symlink(outside_file, real_link)
    except (OSError, NotImplementedError):
        pass
    else:
        try:
            with pytest.raises(s0_mod.Stage0GateError, match="symlink|junction"):
                store.prepare_compile_handoff(sid, tmp_path / "run_real_symlink")
            assert mat_calls == 0
        finally:
            real_link.unlink(missing_ok=True)

    # Tampering with locked/digests.json must fail closed.
    dfile = locked_dir / "digests.json"
    orig_digests = dfile.read_text(encoding="utf-8")
    dfile.write_text(orig_digests.replace(locked["digests"]["target_sha256"], "0" * 64), encoding="utf-8", newline="\n")
    with pytest.raises(s0_mod.Stage0GateError, match="digests"):
        store.prepare_compile_handoff(sid, tmp_path / "run_tamper_digests")
    dfile.write_text(orig_digests, encoding="utf-8", newline="\n")

    # Legacy digests.json omitting overlay_sha256 cleanly re-materializes from trusted ontology_dir
    # (never executes unhashed locked/overlay code).
    sfile = sdir / "session.json"
    orig_session = sfile.read_text(encoding="utf-8")
    legacy_digests = {k: v for k, v in json.loads(orig_digests).items() if k != "overlay_sha256"}
    legacy_session = json.loads(orig_session)
    legacy_session["digests"] = dict(legacy_digests)
    dfile.write_text(json.dumps(legacy_digests, indent=2) + "\n", encoding="utf-8", newline="\n")
    sfile.write_text(json.dumps(legacy_session, indent=2) + "\n", encoding="utf-8", newline="\n")
    ov_compiler.write_bytes(orig_compiler_bytes + b"\n# unhashed legacy tamper\n")
    try:
        run_legacy = tmp_path / "run_legacy"
        legacy_ho = store.prepare_compile_handoff(sid, run_legacy)
        assert mat_calls == 1
        assert legacy_ho["overlay_dir"] == (run_legacy / "stage0" / "overlay").resolve()
        assert (legacy_ho["overlay_dir"] / "compiler" / "intent_compile.py").read_bytes() == orig_compiler_bytes
    finally:
        ov_compiler.write_bytes(orig_compiler_bytes)
        dfile.write_text(orig_digests, encoding="utf-8", newline="\n")
        sfile.write_text(orig_session, encoding="utf-8", newline="\n")

    # Absent locked/overlay cleanly re-materializes into run_dir/stage0/overlay.
    shutil.rmtree(locked_overlay)
    run_fb = tmp_path / "run_fallback"
    fb = store.prepare_compile_handoff(sid, run_fb)
    assert mat_calls == 2
    assert fb["overlay_dir"] == (run_fb / "stage0" / "overlay").resolve()
    assert fb["overlay_dir"].is_dir()

    # ws-indexed collision stripping still preserves sibling docs in a multi-doc YAML file.
    mini_onto = tmp_path / "mini_onto"
    shutil.copytree(ONTO_ROOT / "ontology", mini_onto / "ontology")
    multi_p = mini_onto / "examples" / "specs" / "bundle.yaml"
    multi_p.parent.mkdir(parents=True, exist_ok=True)
    multi_p.write_text(
        "kind: engine_spec\nid: spec/keep-me/target\n---\nkind: engine_spec\nid: spec/collide/target\n",
        encoding="utf-8", newline="\n",
    )
    mini_ws = so_check.Workspace(mini_onto)
    mini_ov = tmp_path / "mini_ov"
    orig_mat(mini_onto, mini_ov, {"kind": "engine_spec", "id": "spec/collide/target", "title": "new"}, ws=mini_ws)
    rem_docs = list(yaml.safe_load_all((mini_ov / "examples" / "specs" / "bundle.yaml").read_text(encoding="utf-8")))
    assert [d["id"] for d in rem_docs] == ["spec/keep-me/target"]


def test_stage0_scrub_host_info_live_env_and_single_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """scrub_host_info tracks live env, preserves non-ASCII case variants, and resolves identity once."""
    monkeypatch.setenv("USERNAME", "zxcv_alpha_user_1")
    monkeypatch.delenv("USER", raising=False)
    assert so_security.scrub_host_info({"note": "hi zxcv_alpha_user_1"})["note"] == "hi <host-id>"

    monkeypatch.setenv("USERNAME", "qwer_beta_user_2")
    res = so_security.scrub_host_info({"a": "hi qwer_beta_user_2", "b": "hi zxcv_alpha_user_1"})
    assert res == {"a": "hi <host-id>", "b": "hi zxcv_alpha_user_1"}

    monkeypatch.setenv("STAGE0_TEST_API_KEY", "super_secret_live_env_tok_987654")
    pub = s0_mod.scrub_public({"note": "leak=super_secret_live_env_tok_987654"}, ontology_dir=ONTO_ROOT)
    assert "super_secret_live_env_tok_987654" not in pub["note"]

    # Non-ASCII tokens sharing .lower() (Turkish dotted 'İ' U+0130 vs 'i\u0307') must both be scrubbed.
    tok_pre = "user\u0130"
    tok_dec = "useri\u0307"
    assert tok_pre.lower() == tok_dec.lower()
    for pair in ((tok_dec, tok_pre), (tok_pre, tok_dec)):
        scrubbed = so_security.scrub_text(
            f"a={tok_pre} b={tok_dec}",
            extra_tokens=pair,
            scrub_identity=False,
        )
        assert scrubbed == "a=<host-id> b=<host-id>"

    monkeypatch.setenv("USERNAME", tok_dec)
    monkeypatch.setenv("USER", tok_pre)
    live_tokens = so_security.runtime_identity_tokens()
    assert tok_dec in live_tokens and tok_pre in live_tokens

    u_count = 0
    h_count = 0

    def fake_user() -> str:
        nonlocal u_count
        u_count += 1
        return "qwer_beta_user_2"

    def fake_host() -> str:
        nonlocal h_count
        h_count += 1
        return "stage0-test-box-99"

    monkeypatch.setattr(getpass, "getuser", fake_user)
    monkeypatch.setattr(socket, "gethostname", fake_host)
    payload = {"items": [{"msg": f"leaf {i} qwer_beta_user_2 on stage0-test-box-99"} for i in range(25)]}
    cleaned = so_security.scrub_host_info(payload)
    assert u_count == 1
    assert h_count == 1
    assert all(it["msg"] == f"leaf {i} <host-id> on <host-id>" for i, it in enumerate(cleaned["items"]))

    # so_stage0.main() must not pre-build catalog when CLI input fails validation.
    cat_calls = 0

    def fail_catalog(*args, **kwargs):
        nonlocal cat_calls
        cat_calls += 1
        raise AssertionError("build_catalog_index should not run before input validation")

    with monkeypatch.context() as mp:
        mp.setattr(so_stage0, "build_catalog_index", fail_catalog)
        rc = so_stage0.main(["plan", "--text", "   ", "--ontology", str(ONTO_ROOT)])
    assert rc == 1 and cat_calls == 0

    # Confirm shared byte-unit regex groups preserved exact regex patterns.
    assert so_extract._IEC_MEM_RE.pattern == r"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*(KiB|MiB|GiB|TiB)(?![A-Za-z0-9_])"
    assert so_extract._DEC_MEM_RE.pattern == r"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*(decKB|decMB|decGB|decTB)(?![A-Za-z0-9_])"
    assert so_extract._BARE_MEM_RE.pattern == r"(?<![A-Za-z0-9_.,])(\d+(?:\.\d+)?)\s*(KB|MB|GB|TB)(?![A-Za-z0-9_])(?!\s*/\s*s)"
    assert so_advisor._BYTE_MENTION_RE.pattern == (
        r"(?<![A-Za-z0-9_.,])(\d+(?:,\d{3})*(?:\.\d+)?)\s*"
        r"(decKB|decMB|decGB|decTB|KiB|MiB|GiB|TiB|KB|MB|GB|TB)(?![A-Za-z0-9_])"
    )
