"""Wave 1a Stage-0 Input-to-Ontology service wrapping ``system-ontology/tools/so_stage0.py``.

Stores sessions under ``<intent-root>/_stage0/<session-id>/`` (separate from Stage-1
``intent-*`` runs), enforces per-session locking, atomic UTF-8 LF persistence, hard confirmation
gating, raw-input validation before scrubbing, positive remote repository URL whitelisting,
host-path/secret scrubbing (preserving passwordless secret-free ``git@``/``ssh://`` URLs via a
per-call nonce), isolation from narrative ``docs`` upload, and 1-step lowering to a run-scoped
ephemeral ``v0.6.1 target.yaml`` overlay plus standard ``intent.task-input/1``.
"""
from __future__ import annotations

from collections.abc import Iterable
import contextlib
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import sys
import threading
import time
from typing import Any, Callable
import uuid

from . import intent_compiler, targets as planner_targets

SESSION_ID = re.compile(r"^stage0-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
MAX_TOML_BYTES = 1 * 1024 * 1024
MAX_RAW_TEXT_BYTES = 256 * 1024
MAX_DOCS_COUNT = 32
_DOC_EXTS = frozenset({".md", ".txt", ".pdf"})
_GATE_CODES = frozenset({"confirmation_gate_blocked", "overlay_blocking_issues", "overlay_integrity_error"})
_TOOLS_LOCK = threading.RLock()
_CANONICAL_TOOLS: tuple[Any, Any, Any] | None = None


class Stage0Error(ValueError):
    """Client-facing validation error (HTTP 400)."""


class Stage0NotFoundError(LookupError):
    """Missing or invalid Stage-0 session ID (HTTP 404)."""


class Stage0GateError(RuntimeError):
    """Hard confirmation gate refusal (HTTP 409)."""


def _load_tools(ontology_dir: Path | None = None):
    """Load the canonical ``system-ontology/tools`` modules once and resolve ``onto`` strictly as data."""
    global _CANONICAL_TOOLS
    onto = intent_compiler.ontology_root(ontology_dir)
    with _TOOLS_LOCK:
        if _CANONICAL_TOOLS is None:
            default_tools = (intent_compiler.ontology_root(None) / "tools").resolve()
            tools_dir = default_tools if (default_tools / "so_stage0.py").is_file() else (onto / "tools").resolve()
            if not (tools_dir / "so_stage0.py").is_file():
                raise RuntimeError("Stage-0 tools not found")
            sdir = str(tools_dir)
            if sdir not in sys.path:
                sys.path.insert(0, sdir)
            import so_probe_harness  # type: ignore[import-not-found]
            import so_security  # type: ignore[import-not-found]
            import so_stage0  # type: ignore[import-not-found]
            _CANONICAL_TOOLS = (so_stage0, so_probe_harness, so_security)
        so_stage0, so_probe_harness, so_security = _CANONICAL_TOOLS
    return onto, so_stage0, so_probe_harness, so_security


def _mask_git_ssh(value: Any, so_security: Any, tokens: dict[str, str], nonce: str) -> Any:
    """Protect whitelisted secret-free ``git@`` / ``ssh://`` URLs from email-pattern redaction."""
    if isinstance(value, dict):
        return {k: _mask_git_ssh(v, so_security, tokens, nonce) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_git_ssh(v, so_security, tokens, nonce) for v in value]
    if isinstance(value, str) and so_security.is_safe_git_ssh_url(value):
        key = f"__S0_SSH_{nonce}_{len(tokens)}__"
        tokens[key] = value
        return key
    return value


def _unmask_git_ssh(value: Any, tokens: dict[str, str]) -> Any:
    if not tokens:
        return value
    if isinstance(value, dict):
        return {k: _unmask_git_ssh(v, tokens) for k, v in value.items()}
    if isinstance(value, list):
        return [_unmask_git_ssh(v, tokens) for v in value]
    if isinstance(value, str) and value in tokens:
        return tokens[value]
    return value


def scrub_public(
    value: Any,
    *,
    ontology_dir: Path | None = None,
    roots: Iterable[str | Path | None] = (),
    scrubber: Callable[[Any], Any] | None = None,
) -> Any:
    """Apply factory root/secret redaction and Stage-0 host-path/identity scrubbing without corrupting safe git SSH URLs."""
    _, _, _, so_security = _load_tools(ontology_dir)
    saved: dict[str, str] = {}
    nonce = uuid.uuid4().hex
    masked = _mask_git_ssh(value, so_security, saved, nonce)
    base_scrub = scrubber if scrubber is not None else intent_compiler.make_scrubber(roots, ontology_dir=ontology_dir)
    scrubbed = so_security.scrub_host_info(base_scrub(masked))
    return _unmask_git_ssh(scrubbed, saved)


def validate_repo_or_raise(repo: str, *, ontology_dir: Path | None = None) -> str:
    """Enforce the canonical repository URL whitelist (plus ``local://<id>``) from ``repo_policy.py``."""
    _, _, _, so_security = _load_tools(ontology_dir)
    ok, reason = so_security.validate_repository_url(repo)
    if not ok:
        raise Stage0Error(f"Invalid repository URL: {reason}")
    return repo


def _validate_filename(raw: Any, field: str, *, allowed_exts: frozenset[str], ext_error: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise Stage0Error(f"{field} must be a non-empty filename")
    name = raw.strip()
    if (
        "/" in name or "\\" in name or ":" in name or "\x00" in name
        or name in (".", "..")
        or name != Path(name).name
        or name != PureWindowsPath(name).name
        or PureWindowsPath(name).is_reserved()
    ):
        raise Stage0Error(f"Invalid filename in {field}: path separators, traversal, and reserved names are forbidden")
    if Path(name).suffix.lower() not in allowed_exts:
        raise Stage0Error(ext_error)
    return name


def list_targets(
    *,
    ontology_dir: Path | None = None,
    roots: Iterable[str | Path | None] = (),
    scrubber: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """List local catalog ``v0.6.1`` targets and discovered IFBench ``.toml`` harnesses."""
    onto, so_stage0, so_probe_harness, _ = _load_tools(ontology_dir)
    catalog = so_stage0.build_catalog_index(onto)
    harnesses = [
        {
            "config_name": h["config_name"],
            "model_alias": (h.get("server") or {}).get("model_alias") or "",
            "context_length": (h.get("server") or {}).get("context_length"),
            "quality_tasks": list(so_probe_harness.quality_tasks_for_set(h)),
            "sha256": h["sha256"],
        }
        for h in catalog["harnesses"].values()
    ]
    return scrub_public({
        "targets": so_stage0.list_public_targets(onto, catalog=catalog),
        "harnesses": harnesses,
        "planner_supported_profiles": sorted(planner_targets.PROFILES),
        "external_model_policy": so_stage0.EXTERNAL_MODEL_POLICY_QUESTION,
    }, ontology_dir=onto, roots=roots, scrubber=scrubber)


def _new_session_id() -> str:
    return time.strftime("stage0-%Y%m%dT%H%M%SZ-", time.gmtime()) + uuid.uuid4().hex[:6]


def _opt_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise Stage0Error(f"Expected string for '{field}'")
    s = value.strip()
    return s or None


def _write_json(path: Path, data: Any, so_stage0: Any) -> None:
    so_stage0.atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_json_safe(path: Path, *, missing_error: type[Exception] = Stage0NotFoundError, missing_msg: str = "Unknown Stage-0 session") -> dict[str, Any]:
    text = intent_compiler.read_run_text(path)
    if text is None:
        raise missing_error(missing_msg)
    try:
        doc = json.loads(text)
    except ValueError:
        raise Stage0Error("Corrupted Stage-0 session record") from None
    if not isinstance(doc, dict):
        raise Stage0Error("Corrupted Stage-0 session record")
    return doc


def _verify_locked_overlay(
    locked_dir: Path,
    onto: Path,
    spec_id: str,
    digests: dict[str, Any],
    so_stage0: Any,
    *,
    scrubber: Callable[[Any], Any] | None = None,
) -> Path | None:
    """Fail-closed integrity check for reusing an already-materialized ``locked/overlay``.

    Returns the resolved immutable overlay path when present and verified (including full-tree
    ``overlay_sha256``), returns ``None`` when ``locked/overlay`` is absent or when a legacy
    ``digests.json`` omits ``overlay_sha256`` (signaling clean re-materialization from ``onto``),
    and raises ``Stage0GateError`` on any symlink/junction, path escape, missing required dir/file,
    or SHA-256 digest mismatch.
    """
    is_link = so_stage0.is_link
    if is_link(locked_dir):
        raise Stage0GateError("Locked directory must not be a symlink or junction")
    raw_ov = locked_dir / "overlay"
    if is_link(raw_ov):
        raise Stage0GateError("Locked overlay must not be a symlink or junction")
    if not raw_ov.exists():
        return None
    locked_root = locked_dir.resolve()
    ov = raw_ov.resolve()
    if ov != locked_root / "overlay" or not ov.is_dir():
        raise Stage0GateError("Locked overlay directory is invalid")
    if ov == onto or ov.is_relative_to(onto) or onto.is_relative_to(ov):
        raise Stage0GateError("Locked overlay overlaps base ontology directory")
    for sub in so_stage0.OVERLAY_REQUIRED_SUBDIRS:
        if (onto / sub).is_dir():
            ov_sub = ov / sub
            if is_link(ov_sub) or not ov_sub.is_dir():
                raise Stage0GateError(f"Locked overlay is missing required directory '{sub}'")
            if not ov_sub.resolve().is_relative_to(ov):
                raise Stage0GateError(f"Locked overlay directory '{sub}' escapes overlay directory")
    for req_rel in (("ontology", "schema.yaml"), ("compiler", "intent_compile.py")):
        if onto.joinpath(*req_rel).is_file():
            ov_file = ov.joinpath(*req_rel)
            if is_link(ov_file) or not ov_file.is_file():
                raise Stage0GateError(f"Locked overlay is missing required file '{'/'.join(req_rel)}'")
            if not ov_file.resolve().is_relative_to(ov):
                raise Stage0GateError(f"Locked overlay file '{'/'.join(req_rel)}' escapes overlay directory")
    ov_target = so_stage0.overlay_target_path(ov, spec_id)
    if is_link(ov_target):
        raise Stage0GateError("Locked overlay target spec must not be a symlink or junction")
    ov_target_resolved = ov_target.resolve()
    if not ov_target_resolved.is_relative_to(ov):
        raise Stage0GateError("Locked overlay target spec escapes overlay directory")
    ov_target_text = intent_compiler.read_run_text(ov_target_resolved)
    if ov_target_text is None:
        raise Stage0GateError("Locked overlay target spec is missing")
    if so_stage0.lf_sha256_text(ov_target_text) != digests.get("target_sha256"):
        raise Stage0GateError("Locked overlay target.yaml SHA-256 digest mismatch")
    if "overlay_sha256" not in digests:
        return None
    expected_overlay_sha = digests.get("overlay_sha256")
    if not isinstance(expected_overlay_sha, str) or not expected_overlay_sha:
        raise Stage0GateError("Locked overlay_sha256 digest is invalid")
    try:
        actual_overlay_sha = so_stage0.compute_overlay_tree_sha256(ov)
    except so_stage0.Stage0ValidationError as exc:
        msg = str(scrub_public(str(getattr(exc, "message", exc)), ontology_dir=onto, scrubber=scrubber))
        raise Stage0GateError(f"Locked overlay integrity check failed: {msg}") from None
    if actual_overlay_sha != expected_overlay_sha:
        raise Stage0GateError("Locked overlay SHA-256 tree digest mismatch")
    return ov


def _raise_stage0_exc(
    exc: Any,
    ontology_dir: Path,
    *,
    scrubber: Callable[[Any], Any] | None = None,
) -> None:
    raw_msg = str(getattr(exc, "message", str(exc)))
    msg = str(scrub_public(raw_msg, ontology_dir=ontology_dir, scrubber=scrubber))
    if getattr(exc, "code", None) in _GATE_CODES:
        raise Stage0GateError(msg) from None
    raise Stage0Error(msg) from None


def _parse_docs(raw_docs: Any, so_security: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_docs, list):
        raise Stage0Error("docs must be a list")
    if len(raw_docs) > MAX_DOCS_COUNT:
        raise Stage0Error(f"docs exceeds maximum of {MAX_DOCS_COUNT} entries")
    docs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, d in enumerate(raw_docs):
        if not isinstance(d, dict):
            raise Stage0Error(f"docs[{idx}] must be an object")
        fname = _validate_filename(
            d.get("filename") if d.get("filename") is not None else f"doc-{idx + 1}.txt",
            f"docs[{idx}].filename",
            allowed_exts=_DOC_EXTS,
            ext_error="Narrative docs only accept .md, .txt, or .pdf; pass IFBench configs via harness_toml instead",
        )
        explicit_id = _opt_str(d.get("id"), f"docs[{idx}].id")
        if explicit_id is not None:
            if not intent_compiler.RESOURCE_ID.fullmatch(explicit_id):
                raise Stage0Error(f"Invalid docs[{idx}].id (expected ^[a-z0-9][a-z0-9-]*$)")
            did = explicit_id
        else:
            base_id = intent_compiler.resource_id(f"doc-{Path(fname).stem}", "doc")
            did = base_id
            suffix = 2
            while did in seen_ids:
                did = f"{base_id}-{suffix}"
                suffix += 1
        if did in seen_ids:
            raise Stage0Error(f"Duplicate document id '{did}'")
        seen_ids.add(did)
        excerpt = d.get("excerpt") if isinstance(d.get("excerpt"), str) else (d.get("content") if isinstance(d.get("content"), str) else "")
        if excerpt and so_security.find_host_paths(excerpt):
            raise Stage0Error(f"docs[{idx}] contains a local host filesystem path")
        docs.append({"id": did, "filename": fname, **({"excerpt": excerpt[:8000]} if excerpt else {})})
    return docs


def _parse_compile_options(payload, ontology_dir):
    nested = payload.get("compile_options")
    if nested is not None and not isinstance(nested, dict):
        raise Stage0Error("compile_options must be a JSON object")
    try:
        merged = {
            **(intent_compiler.compile_options(nested, ontology_dir) if isinstance(nested, dict) else {}),
            **intent_compiler.compile_options(payload, ontology_dir),
        }
        return intent_compiler.compile_options(merged, ontology_dir) if merged else {}
    except ValueError as exc:
        raise Stage0Error(str(exc)) from None


def _parse_request(
    payload: dict[str, Any],
    *,
    ontology_dir: Path,
    scrubber: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    _, so_stage0, _, so_security = _load_tools(ontology_dir)
    raw_text = payload.get("text") if payload.get("text") is not None else payload.get("raw_text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise Stage0Error("Expected non-empty text")
    if len(raw_text.encode("utf-8")) > MAX_RAW_TEXT_BYTES:
        raise Stage0Error(f"Input text exceeds {MAX_RAW_TEXT_BYTES // 1024} KiB limit")
    if so_security.find_host_paths(raw_text):
        raise Stage0Error(
            "Input text contains a local host filesystem path. Remove local paths from prose and use resource attachments or local://<id>."
        )

    raw_repo = payload["repo"] if payload.get("repo") is not None else payload.get("engine_repo")
    if raw_repo is None or raw_repo == "":
        repo = None
    elif not isinstance(raw_repo, str):
        raise Stage0Error("Expected string for 'repo'")
    else:
        repo = validate_repo_or_raise(raw_repo, ontology_dir=ontology_dir)

    raw_slug = payload["slug"] if payload.get("slug") is not None else payload.get("id")
    slug = _opt_str(raw_slug, "slug")
    if slug is not None and not intent_compiler.RESOURCE_ID.fullmatch(slug):
        raise Stage0Error("Invalid contract slug (expected ^[a-z0-9][a-z0-9-]*$)")

    hints: dict[str, str] = {}
    for src_key, dst_key in (
        ("target", "target"), ("model", "model"),
        ("revision", "engine_revision"), ("engine_revision", "engine_revision"),
        ("harness", "harness"),
    ):
        val = _opt_str(payload.get(src_key), src_key)
        if val is not None:
            hints[dst_key] = val
    if repo is not None:
        hints["engine_repo"] = repo
    if "engine_revision" in hints:
        ok_rev, rev_reason = so_security.validate_revision(hints["engine_revision"])
        if not ok_rev:
            raise Stage0Error(f"Invalid engine revision: {rev_reason}")

    docs = _parse_docs(payload["docs"], so_security) if payload.get("docs") is not None else []

    harness_toml: dict[str, str] | None = None
    if payload.get("harness_toml") is not None:
        ht = payload["harness_toml"]
        if not isinstance(ht, dict):
            raise Stage0Error("harness_toml must be an object with filename and content")
        hname = _validate_filename(
            ht.get("filename") if ht.get("filename") is not None else "harness.toml",
            "harness_toml.filename",
            allowed_exts=frozenset({".toml"}),
            ext_error="harness_toml requires a .toml filename",
        )
        hcontent = ht.get("content")
        if not isinstance(hcontent, str) or not hcontent.strip():
            raise Stage0Error("harness_toml requires non-empty string content")
        if len(hcontent.encode("utf-8")) > MAX_TOML_BYTES:
            raise Stage0Error("harness_toml exceeds 1 MiB limit")
        harness_toml = {"filename": hname, "content": hcontent}

    raw_answers = payload.get("answers")
    if raw_answers is None:
        answers_clean: dict[str, Any] = {}
    elif isinstance(raw_answers, dict):
        # Validate RAW answers BEFORE scrubbing so credentialed ssh:// URLs and host paths fail with 400.
        try:
            validated = so_stage0.validate_answers(raw_answers)
        except so_stage0.Stage0ValidationError as exc:
            _raise_stage0_exc(exc, ontology_dir, scrubber=scrubber)
        answers_clean = scrub_public(validated, ontology_dir=ontology_dir, scrubber=scrubber)
    else:
        raise Stage0Error("answers must be a JSON object")

    options = _parse_compile_options(payload, ontology_dir)
    return {
        **({"compile_options": options} if options else {}),
        "raw_text": raw_text.strip(), "slug": slug, "hints": hints,
        "docs": docs, "harness_toml": harness_toml, "answers": answers_clean,
    }


class Stage0SessionStore:
    """Thread-safe file-backed Stage-0 session persistence isolated under ``<root>/_stage0``."""

    def __init__(
        self,
        root: Path,
        *,
        ontology_dir: Path | None = None,
        roots: Iterable[str | Path | None] = (),
        advisor_invoke: Callable[[str, str], Any] | None = None,
        llm_extractor: Callable[[str, list[dict[str, str]]], list[dict[str, Any]]] | None = None,
    ):
        raw_root = Path(root).expanduser()
        raw_onto = Path(ontology_dir).expanduser() if ontology_dir else intent_compiler.ontology_root()
        self.root = raw_root.resolve()
        self.base_dir = self.root / "_stage0"
        self.ontology_dir = raw_onto.resolve()
        self._roots = (self.root, raw_root, self.ontology_dir, raw_onto, *roots)
        self._scrub = intent_compiler.make_scrubber(self._roots, ontology_dir=self.ontology_dir)
        self.advisor_invoke = advisor_invoke
        self.llm_extractor = llm_extractor
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, list[Any]] = {}

    @contextlib.contextmanager
    def _lock_for(self, session_id: str):
        with self._locks_guard:
            entry = self._session_locks.get(session_id)
            if entry is None:
                entry = [threading.RLock(), 0]
                self._session_locks[session_id] = entry
            entry[1] += 1
            lock: threading.RLock = entry[0]
        acquired = False
        try:
            lock.acquire()
            acquired = True
            yield lock
        finally:
            if acquired:
                lock.release()
            with self._locks_guard:
                entry[1] -= 1
                if entry[1] == 0 and self._session_locks.get(session_id) is entry:
                    self._session_locks.pop(session_id, None)

    def _dir(self, session_id: str) -> Path:
        if not SESSION_ID.fullmatch(session_id or ""):
            raise Stage0NotFoundError("Unknown Stage-0 session")
        d = (self.base_dir / session_id).resolve()
        if d.parent != self.base_dir or not d.is_dir():
            raise Stage0NotFoundError("Unknown Stage-0 session")
        return d

    def _public(self, data: Any) -> Any:
        return scrub_public(data, ontology_dir=self.ontology_dir, scrubber=self._scrub)

    def create_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise Stage0Error("Expected JSON object")
        onto, so_stage0, so_probe_harness, _ = _load_tools(self.ontology_dir)
        parsed = _parse_request(payload, ontology_dir=onto, scrubber=self._scrub)
        now = time.time()
        raw_sid = _opt_str(payload.get("session_id"), "session_id")
        # Validate raw_sid BEFORE allocating a lock; never serialize unrelated brand-new sessions.
        existing_dir = self._dir(raw_sid) if raw_sid else None
        lock_cm = self._lock_for(raw_sid) if raw_sid else contextlib.nullcontext()

        with lock_cm:
            is_new_dir = True
            if raw_sid and existing_dir is not None:
                prev = _read_json_safe(existing_dir / "session.json")
                if prev.get("locked"):
                    session_id = _new_session_id()
                    sdir = self.base_dir / session_id
                    created = now
                else:
                    session_id = raw_sid
                    sdir = existing_dir
                    created = prev.get("created", now)
                    is_new_dir = False
            else:
                session_id = _new_session_id()
                sdir = self.base_dir / session_id
                created = now

            try:
                plan = so_stage0.build_stage0_plan(
                    parsed["raw_text"], onto_dir=onto, slug=parsed["slug"],
                    hints=parsed["hints"], compile_options=parsed.get("compile_options"), docs=parsed["docs"], harness_toml=parsed["harness_toml"],
                    answers=parsed["answers"], plan_id=session_id,
                    llm_extractor=self.llm_extractor, advisor_invoke=self.advisor_invoke,
                )
            except (so_stage0.Stage0ValidationError, so_probe_harness.HarnessProbeError) as exc:
                _raise_stage0_exc(exc, onto, scrubber=self._scrub)

            stored_req = self._public({k: v for k, v in parsed.items() if k != "answers"})
            pub_plan = self._public(plan)
            created_val = created if isinstance(created, (int, float)) else self._public(created)
            # pub_plan was just produced by self._public; sibling fields contain no unscrubbed strings.
            record = {
                "id": session_id, "created": created_val, "updated": now,
                "locked": False, "compiled_intent_id": None, "state": pub_plan["state"],
                "stage0_plan": pub_plan, "target_yaml": None, "task_input": None,
                "overlay_check": None, "digests": None,
            }
            if is_new_dir:
                sdir.mkdir(parents=True, exist_ok=False)
            try:
                _write_json(sdir / "request.json", stored_req, so_stage0)
                _write_json(sdir / "stage0_plan.json", pub_plan, so_stage0)
                _write_json(sdir / "session.json", record, so_stage0)
            except Exception:
                if is_new_dir:
                    shutil.rmtree(sdir, ignore_errors=True)
                raise
            return record

    def get(self, session_id: str) -> dict[str, Any]:
        sdir = self._dir(session_id)
        return self._public(_read_json_safe(sdir / "session.json"))

    def confirm(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise Stage0Error("Expected JSON object")
        onto, so_stage0, so_probe_harness, so_security = _load_tools(self.ontology_dir)
        sdir = self._dir(session_id)

        with self._lock_for(session_id):
            prev = _read_json_safe(sdir / "session.json")
            stored_req = _read_json_safe(sdir / "request.json")

            options = _parse_compile_options(payload, onto)
            new_answers = payload.get("answers")
            if new_answers is not None and not isinstance(new_answers, dict):
                raise Stage0Error("answers must be a JSON object")
            if prev.get("locked"):
                locked_options = stored_req.get("compile_options", {})
                if any(locked_options.get(k) != v for k, v in options.items()):
                    raise Stage0GateError("Locked Stage-0 compile options are immutable")
                if new_answers or (isinstance(payload.get("text"), str) and payload["text"].strip()):
                    raise Stage0GateError("Locked Stage-0 plan is immutable; create a new plan session to revise")
                return self._public(prev)

            merged = dict((prev.get("stage0_plan") or {}).get("answers") or {})
            if isinstance(new_answers, dict):
                for k, v in new_answers.items():
                    if v is None:
                        merged.pop(str(k), None)
                    else:
                        merged[str(k)] = v
            # Validate RAW merged answers BEFORE scrubbing so credentialed URLs and host paths return 400.
            try:
                merged = self._public(so_stage0.validate_answers(merged))
            except so_stage0.Stage0ValidationError as exc:
                _raise_stage0_exc(exc, onto, scrubber=self._scrub)

            updated_req = dict(stored_req)
            if options:
                updated_req["compile_options"] = _parse_compile_options(
                    {**stored_req.get("compile_options", {}), **options}, onto,
                )
            if payload.get("text") is not None:
                if not isinstance(payload["text"], str):
                    raise Stage0Error("Expected string for 'text'")
                new_txt = payload["text"].strip()
                if new_txt:
                    if len(new_txt.encode("utf-8")) > MAX_RAW_TEXT_BYTES:
                        raise Stage0Error(f"Updated text exceeds {MAX_RAW_TEXT_BYTES // 1024} KiB limit")
                    if so_security.find_host_paths(new_txt):
                        raise Stage0Error("Updated text contains a local host filesystem path")
                    updated_req["raw_text"] = new_txt

            try:
                catalog = so_stage0.build_catalog_index(onto)
                plan = so_stage0.build_stage0_plan(
                    updated_req["raw_text"], onto_dir=onto, slug=updated_req.get("slug"),
                    hints=updated_req.get("hints"), compile_options=updated_req.get("compile_options"), docs=updated_req.get("docs"),
                    harness_toml=updated_req.get("harness_toml"), answers=merged,
                    plan_id=session_id, llm_extractor=self.llm_extractor, advisor_invoke=self.advisor_invoke,
                    catalog=catalog,
                )
            except (so_stage0.Stage0ValidationError, so_probe_harness.HarnessProbeError) as exc:
                _raise_stage0_exc(exc, onto, scrubber=self._scrub)

            plan = self._public(plan)
            want_lock = bool(payload.get("lock", False))
            locked_flag = False
            target_yaml = None
            task_input = None
            overlay_check = None
            digests = None

            if want_lock:
                if plan["state"] != "READY_TO_LOCK" or (plan.get("total_blocking_questions") or 0) > 0:
                    raise Stage0GateError(
                        f"Confirmation gate blocked ({plan.get('blocked_reason') or 'unresolved_questions'}): "
                        f"{max(len(plan['questions']), int(plan.get('total_blocking_questions') or 0))} blocking question(s) remain"
                    )
                locked_dir = sdir / "locked"
                try:
                    mat = so_stage0.lock_and_materialize(plan, locked_dir, onto_dir=onto, ws=catalog["workspace"])
                except so_stage0.Stage0ValidationError as exc:
                    shutil.rmtree(locked_dir, ignore_errors=True)
                    _raise_stage0_exc(exc, onto, scrubber=self._scrub)
                if not mat["overlay_check"]["ok"]:
                    shutil.rmtree(locked_dir, ignore_errors=True)
                    summary_issues = "; ".join(
                        f"{i['path']}: {i['message']}" for i in (mat["overlay_check"].get("blocking_issues") or [])[:3]
                    )
                    raise Stage0GateError(
                        str(self._public(f"Overlay check failed ({mat['overlay_check'].get('conclusion')}): {summary_issues}"))
                    )
                locked_flag = True
                plan = self._public(mat["plan"])
                target_yaml = self._public(mat["target_yaml"])
                task_input = self._public(mat["task_input"])
                overlay_check = self._public(mat["overlay_check"])
                digests = self._public(dict(mat["digests"]))
                # Recompute plan_sha256 if redact.sanitize altered any string, keeping digests.json exact.
                digests["plan_sha256"] = so_stage0.compute_plan_sha256(plan)
                plan["digests"] = dict(digests)
                _write_json(locked_dir / "stage0_plan.json", plan, so_stage0)
                _write_json(locked_dir / "digests.json", digests, so_stage0)

            now = time.time()
            created_val = prev.get("created", now)
            if not isinstance(created_val, (int, float)):
                created_val = self._public(created_val)
            compiled_id = self._public(prev.get("compiled_intent_id"))
            # Every nested object in record was just produced by self._public; avoid re-walking the tree.
            record = {
                "id": session_id, "created": created_val, "updated": now,
                "locked": locked_flag, "compiled_intent_id": compiled_id,
                "state": plan["state"], "stage0_plan": plan, "target_yaml": target_yaml,
                "task_input": task_input, "overlay_check": overlay_check, "digests": digests,
            }
            _write_json(sdir / "request.json", self._public(updated_req), so_stage0)
            _write_json(sdir / "stage0_plan.json", plan, so_stage0)
            _write_json(sdir / "session.json", record, so_stage0)
            return record

    def prepare_compile_handoff(self, session_id: str, run_dir: Path) -> dict[str, Any]:
        """Verify locked SHA-256 digests and reuse the verified ``locked/overlay``, or re-materialize into ``run_dir / 'stage0'`` when absent or legacy."""
        onto, so_stage0, _, _ = _load_tools(self.ontology_dir)
        sdir = self._dir(session_id)
        with self._lock_for(session_id):
            rec = _read_json_safe(sdir / "session.json")
            if not rec.get("locked"):
                raise Stage0GateError(
                    f"Stage-0 session {session_id} is not locked (state={rec.get('state')}). Confirm and lock before compiling."
                )
            ov_check = rec.get("overlay_check") or {}
            if not ov_check.get("ok"):
                raise Stage0GateError(f"Locked overlay has blocking issues: {ov_check.get('conclusion') or 'unknown'}")

            locked_dir = sdir / "locked"
            target_text = intent_compiler.read_run_text(locked_dir / "target.yaml")
            task_text = intent_compiler.read_run_text(locked_dir / "task.json")
            if target_text is None or task_text is None:
                raise Stage0Error("Locked Stage-0 artifacts are missing")
            digests = _read_json_safe(locked_dir / "digests.json", missing_error=Stage0Error, missing_msg="Locked Stage-0 digests.json is missing")
            saved_plan = _read_json_safe(locked_dir / "stage0_plan.json", missing_error=Stage0Error, missing_msg="Locked Stage-0 stage0_plan.json is missing")
            if not isinstance(rec.get("digests"), dict) or digests != rec["digests"]:
                raise Stage0GateError("Locked digests.json does not match session record")
            if so_stage0.lf_sha256_text(target_text) != digests.get("target_sha256"):
                raise Stage0GateError("Locked target.yaml SHA-256 digest mismatch")
            if so_stage0.lf_sha256_text(task_text) != digests.get("task_input_sha256"):
                raise Stage0GateError("Locked task.json SHA-256 digest mismatch")
            if so_stage0.compute_plan_sha256(saved_plan) != digests.get("plan_sha256"):
                raise Stage0GateError("Locked stage0_plan.json SHA-256 digest mismatch")

            try:
                target_spec = so_stage0.load_yaml_strict(target_text, label="target.yaml")
                task_input = json.loads(task_text)
            except (so_stage0.Stage0ValidationError, ValueError) as exc:
                _raise_stage0_exc(exc, onto, scrubber=self._scrub)
            if not isinstance(target_spec, dict) or not isinstance(target_spec.get("id"), str) or target_spec["id"] != digests.get("spec_id"):
                raise Stage0GateError("Locked target.yaml spec_id does not match digests.json")
            eng = (task_input.get("anchors") or {}).get("engine") or {}
            repo = validate_repo_or_raise(str(eng.get("repository") or ""), ontology_dir=onto)
            rev = str(eng.get("revision") or "")

            stage0_run = Path(run_dir).resolve() / "stage0"
            stage0_run.mkdir(parents=True, exist_ok=True)
            # Reuse verified read-only locked/overlay directly; re-materialize when absent or legacy.
            reused_overlay = _verify_locked_overlay(
                locked_dir, onto, target_spec["id"], digests, so_stage0, scrubber=self._scrub,
            )
            if reused_overlay is not None:
                overlay_dir = reused_overlay
            else:
                overlay_dir = stage0_run / "overlay"
                try:
                    so_stage0.materialize_overlay(
                        onto, overlay_dir, target_spec, ws=so_stage0.get_cached_workspace(onto),
                    )
                except so_stage0.Stage0ValidationError as exc:
                    _raise_stage0_exc(exc, onto, scrubber=self._scrub)
            for fname in ("stage0_plan.json", "target.yaml", "task.json", "digests.json"):
                src = locked_dir / fname
                if src.is_file():
                    shutil.copy2(src, stage0_run / fname)

            ic = saved_plan.get("intent_choices") or {}
            sf = saved_plan.get("system_facts") or {}
            summary = self._public({
                "session_id": session_id, "spec_id": target_spec["id"],
                "digests": digests, "planner_seam": sf.get("planner_seam"),
                "overlay_conclusion": ov_check.get("conclusion"),
                "mode": ic.get("mode"), "freedom": ic.get("freedom"), "safety_bar": ic.get("safety_bar"),
            })
            _write_json(stage0_run / "summary.json", summary, so_stage0)

        return {
            "overlay_dir": overlay_dir, "target_id": target_spec["id"],
            "task_input": task_input, "slug": task_input["task_id"],
            "repo": repo, "revision": rev, "summary": summary,
        }

    def mark_compiled(self, session_id: str, intent_id: str) -> str | None:
        """Record ``compiled_intent_id`` on the session and return the prior value."""
        _, so_stage0, _, _ = _load_tools(self.ontology_dir)
        sdir = self._dir(session_id)
        with self._lock_for(session_id):
            rec = _read_json_safe(sdir / "session.json")
            prev = rec.get("compiled_intent_id")
            rec["compiled_intent_id"] = intent_id
            rec["updated"] = time.time()
            _write_json(sdir / "session.json", self._public(rec), so_stage0)
            return prev if isinstance(prev, str) else None

    def unmark_compiled(
        self,
        session_id: str,
        intent_id: str,
        *,
        restore_intent_id: str | None = None,
    ) -> bool:
        """Revert ``compiled_intent_id`` if it still points to ``intent_id``."""
        _, so_stage0, _, _ = _load_tools(self.ontology_dir)
        try:
            sdir = self._dir(session_id)
            with self._lock_for(session_id):
                rec = _read_json_safe(sdir / "session.json")
                if rec.get("compiled_intent_id") != intent_id:
                    return False
                rec["compiled_intent_id"] = restore_intent_id
                rec["updated"] = time.time()
                _write_json(sdir / "session.json", self._public(rec), so_stage0)
                return True
        except Stage0NotFoundError:
            return False
