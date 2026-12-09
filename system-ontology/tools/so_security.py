"""Shared security, repository URL & revision validation, and host-info scrubbing helpers.

Pure Python standard library; zero third-party dependencies.
"""
from __future__ import annotations

import functools
import getpass
import hashlib
import importlib.util
import os
import pathlib
import re
import socket
import threading
from typing import Any

# Canonical repository URL whitelist lives in compiler/scripts/repo_policy.py.
_REPO_POLICY_LOCK = threading.Lock()
_REPO_POLICY: Any = None
_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{6,127}$")

# Detects case-insensitive file: URIs, absolute POSIX roots, home-relative ~/, Windows drive paths,
# and UNC paths while avoiding short non-path tokens like "a:b/c" or "x:on/off".
HOST_PATH_RE = re.compile(
    r"""(?<![\w./+-])(?:"""
    r"""(?i:file:/{1,3})[^\s"'\x60<>|]+"""
    r"""|(?:~[/\\]|/(?:home|Users|root|srv|data|mnt|usr|tmp|var|opt|etc|proc|Volumes|media|run|sys|dev|private/(?:tmp|var))[/\\])[^\s"'\x60<>|]*"""
    r"""|(?<![A-Za-z0-9_])[A-Za-z]:(?:[/\\][^\s"'\x60<>|]*|[A-Za-z0-9_.-]+\\[^\s"'\x60<>|]*)"""
    r"""|(?<![A-Za-z0-9_])[C-Zc-z]:(?!/)[A-Za-z0-9_.-]{3,}/[A-Za-z0-9_.~/-]+"""
    r"""|\\\\(?:(?:\?\\UNC\\)?[\w.-]+)\\[^\s"'\x60<>|]+"""
    r""")"""
)

_TOKEN_PREFIXES = ("sk-", "ghp_", "gho_", "github_pat_", "glpat-")
_TOKEN_PREFIX_ALT = "|".join(re.escape(p) for p in _TOKEN_PREFIXES)


def _redact_url_creds(match: re.Match[str]) -> str:
    return match.group(0).split("://", 1)[0] + "://<redacted>@"


# Necessary substring guards paired with each pattern; rules apply sequentially.
_SECRET_RULES: tuple[tuple[re.Pattern[str], Any, Any], ...] = (
    (
        re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "<redacted>",
        lambda s: "eyJ" in s,
    ),
    (
        re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{16,}"),
        "<redacted>",
        lambda s: ("b" in s or "B" in s) and "bearer" in s.lower(),
    ),
    (
        re.compile(rf"(?<![A-Za-z0-9])(?:{_TOKEN_PREFIX_ALT})[A-Za-z0-9_-]{{16,}}"),
        "<redacted>",
        lambda s: any(p in s for p in _TOKEN_PREFIXES),
    ),
    (
        re.compile(r"(?i)(?:https?|ssh|git)://[^/\s:@]+:[^/\s@]+@"),
        _redact_url_creds,
        lambda s: "@" in s and "://" in s,
    ),
    (
        re.compile(r"(?i)https?://[^/\s:@]+@"),
        _redact_url_creds,
        lambda s: "@" in s and "://" in s,
    ),
    (
        re.compile(
            r"""(?ix)(?:access_token|refresh_token|id_token|api_key|password|secret|token)["']?\s*[:=]\s*["']?[A-Za-z0-9_./+-]{12,}"""
        ),
        "<redacted>",
        lambda s: ":" in s or "=" in s,
    ),
)
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = tuple(pat for pat, _, _ in _SECRET_RULES)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_|-)(?:api_?keys?|secrets?|passwords?|passwds?|private_?keys?|access_?keys?|"
    r"auth_?tokens?|access_?tokens?|refresh_?tokens?|id_?tokens?|authorization|cookies?|credentials?)(?:$|_|-)"
)

_GENERIC_IDENTITY_NAMES = frozenset({
    "user", "root", "admin", "runner", "app", "test", "guest", "ubuntu", "ci", "bot", "dev",
    "linux", "docker", "container", "localhost", "server", "client", "worker", "node", "host",
    "spark", "dgx", "dgx-spark", "jetson", "orin", "gb10", "llama", "cuda", "arm64", "x86_64",
    "mode", "plan", "text", "data", "pool", "unit", "kind", "name", "seed", "model", "target",
    "spec", "mimo", "muse", "qwen",
})

# Structured identifier/enum/digest keys exempt from standalone OS username/hostname substitution
# (host paths and secret patterns are still always scrubbed). Free-text answer values like
# quality_threshold are NOT listed here so identity tokens in prose are still scrubbed.
_PROTECTED_VALUE_KEYS = frozenset({
    "id", "plan_id", "session_id", "task_id", "slug", "schema", "kind", "state", "blocked_reason",
    "target", "target_id", "target_spec", "spec_id", "select_target",
    "mismatched_target_id", "target_model", "mismatch_kind", "ambiguous_fields",
    "model", "hardware", "environment",
    "pool", "default_pool", "pool_kind", "profile", "mode", "freedom", "safety_bar",
    "unit", "unit_basis", "memory_candidate", "memory_limit", "context_length",
    "status", "resolution", "provenance_class", "source_ref", "repository", "engine_repo",
    "revision", "sha256", "plan_sha256", "target_sha256", "task_input_sha256", "overlay_sha256", "config_name",
    "format", "recommended_option_id", "advisor_strategy", "harness_conflict", "quantity",
    "equivalence", "family", "verdict", "outcome", "checkpoint", "compiled_intent_id",
})


def lf_sha256_text(text: str) -> str:
    """Compute SHA-256 over LF-normalized UTF-8 text."""
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")).hexdigest()


def is_cjk(text: str, *, min_chars: int = 4) -> bool:
    """Return True when ``text`` contains at least ``min_chars`` CJK Unified Ideographs."""
    return sum(1 for ch in (text or "") if "\u4e00" <= ch <= "\u9fff") >= min_chars


def strip_thousands_commas(text: str) -> str:
    """Remove thousands separators across arbitrarily long numbers (e.g. ``1,000,000`` -> ``1000000``)."""
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", str(text or ""))


def has_secret_pattern(text: str) -> bool:
    return any(pat.search(text) for pat in _SECRET_PATTERNS)


def _has_control_char(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _get_repo_policy() -> Any:
    """Lazily load sibling ``compiler/scripts/repo_policy.py`` without touching ``sys.path`` or ``sys.modules``."""
    global _REPO_POLICY
    if _REPO_POLICY is not None:
        return _REPO_POLICY
    with _REPO_POLICY_LOCK:
        if _REPO_POLICY is not None:
            return _REPO_POLICY
        policy_path = pathlib.Path(__file__).resolve().parent.parent / "compiler" / "scripts" / "repo_policy.py"
        if not policy_path.is_file():
            raise RuntimeError("Unable to load sibling compiler/scripts/repo_policy.py")
        spec = importlib.util.spec_from_file_location("_so_security_repo_policy", policy_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Unable to load sibling compiler/scripts/repo_policy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _REPO_POLICY = mod
        return mod


def validate_repository_url(
    value: Any,
    *,
    allow_local_id: bool = True,
    origin_url: bool = False,
    field: str = "repository",
) -> tuple[bool, str]:
    """Return ``(ok, reason)`` delegating strictly to canonical ``compiler/scripts/repo_policy.py``."""
    if not isinstance(value, str) or not value:
        return False, f"{field} must be a non-empty string"
    policy = _get_repo_policy()
    try:
        if origin_url:
            policy.check_origin_url(field, value)
        else:
            policy.check_repository_value(field, value, allow_local_id=allow_local_id)
    except ValueError as exc:
        return False, str(exc)
    if has_secret_pattern(value) or "<redacted>" in value.lower():
        return False, f"{field} must not contain embedded tokens or redacted placeholders"
    return True, ""


def validate_revision(rev: str) -> tuple[bool, str]:
    """Return ``(ok, reason)`` checking a git revision pin (blocks short refs, flags, whitespace, host paths)."""
    if not isinstance(rev, str) or not rev.strip():
        return False, "engine revision must be a non-empty string"
    if _has_control_char(rev):
        return False, "engine revision must not contain control characters"
    cleaned = rev.strip()
    if cleaned.startswith("-"):
        return False, "engine revision must not begin with '-'"
    if ".." in cleaned or not _REVISION_RE.fullmatch(cleaned) or find_host_paths(cleaned):
        return False, "engine revision must be >= 7 safe ref characters (^[A-Za-z0-9][A-Za-z0-9._/-]*$) without '..' or host paths"
    return True, ""


def is_safe_git_ssh_url(text: str) -> bool:
    """Return True when ``text`` is a whitelisted, secret-free passwordless SCP or ``ssh://`` URL."""
    if not isinstance(text, str) or not text:
        return False
    policy = _get_repo_policy()
    is_ssh = policy.is_scp_repository(text) or (
        text.lower().startswith("ssh://") and policy.is_valid_repository(text, allow_local_id=False)
    )
    return is_ssh and not has_secret_pattern(text)


def _split_non_scp_segments(text: str) -> list[tuple[bool, str]]:
    """Split ``text`` into ``(is_scp, chunk)`` pairs so valid SCP specs survive host-path scanning."""
    if "@" not in text:
        return [(False, text)]
    policy = _get_repo_policy()
    out: list[tuple[bool, str]] = []
    pos = 0
    for match in policy.SCP_TOKEN_RE.finditer(text):
        if policy.is_scp_repository(match.group(0)):
            if match.start() > pos:
                out.append((False, text[pos:match.start()]))
            out.append((True, match.group(0)))
            pos = match.end()
    if pos < len(text):
        out.append((False, text[pos:]))
    return out


def find_host_paths(text: str) -> list[str]:
    """Return all host path spans matched in ``text``, ignoring valid SCP repository tokens."""
    if not isinstance(text, str) or not text:
        return []
    found: list[str] = []
    for is_scp, chunk in _split_non_scp_segments(text):
        if not is_scp:
            found.extend(m.group(0) for m in HOST_PATH_RE.finditer(chunk))
    return found


def contains_host_path(value: Any) -> bool:
    """Recursively return True if any string key or leaf inside ``value`` matches ``HOST_PATH_RE``."""
    if isinstance(value, str):
        return bool(find_host_paths(value))
    if isinstance(value, dict):
        return any(contains_host_path(k) or contains_host_path(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_host_path(v) for v in value)
    return False


def runtime_identity_tokens() -> tuple[str, ...]:
    """Return deduplicated live OS username and hostname tokens eligible for scrubbing."""
    tokens: list[str] = []
    candidates = [os.environ.get("USERNAME", ""), os.environ.get("USER", "")]
    try:
        candidates.append(getpass.getuser())
    except Exception:
        pass
    try:
        candidates.append(socket.gethostname())
    except Exception:
        pass
    seen: set[str] = set()
    for raw in candidates:
        tok = (raw or "").strip()
        if len(tok) < 4 or tok.lower() in _GENERIC_IDENTITY_NAMES:
            continue
        dedup_key = tok.lower() if tok.isascii() else tok
        if dedup_key not in seen:
            seen.add(dedup_key)
            tokens.append(tok)
    return tuple(tokens)


@functools.lru_cache(maxsize=64)
def _compile_identity_re(tokens: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![A-Za-z0-9_./-])(?:{'|'.join(re.escape(t) for t in tokens)})(?![A-Za-z0-9_./-])",
        re.IGNORECASE,
    )


def _build_scrub_context(
    extra_tokens: tuple[str, ...] = (),
    scrub_identity: bool = True,
) -> re.Pattern[str] | None:
    """Resolve live identity tokens once and return a cached compiled alternation regex."""
    raw_tokens: list[str] = list(extra_tokens)
    if scrub_identity:
        raw_tokens.extend(runtime_identity_tokens())
    seen: set[str] = set()
    uniq: list[str] = []
    for raw in raw_tokens:
        if raw and len(raw) >= 4:
            dedup_key = raw.lower() if raw.isascii() else raw
            if dedup_key not in seen:
                seen.add(dedup_key)
                uniq.append(raw)
    if not uniq:
        return None
    uniq.sort(key=lambda t: (-len(t), t))
    return _compile_identity_re(tuple(uniq))


def _scrub_text_with_re(text: str, identity_re: re.Pattern[str] | None) -> str:
    if not text:
        return text
    if "/" in text or "\\" in text:
        out = "".join(
            chunk if is_scp else HOST_PATH_RE.sub("<local-path>", chunk)
            for is_scp, chunk in _split_non_scp_segments(text)
        )
    else:
        out = text
    for pat, repl, guard in _SECRET_RULES:
        if guard(out):
            out = pat.sub(repl, out)
    if identity_re is not None:
        out = identity_re.sub("<host-id>", out)
    return out


def scrub_text(text: str, *, extra_tokens: tuple[str, ...] = (), scrub_identity: bool = True) -> str:
    """Scrub host filesystem paths, secrets, and standalone OS username/hostname tokens from ``text``."""
    return _scrub_text_with_re(text, _build_scrub_context(extra_tokens, scrub_identity))


def _is_nonempty_secret_value(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (dict, list, tuple)):
        return len(v) > 0
    return True


def _scrub_node(
    value: Any,
    *,
    identity_re: re.Pattern[str] | None,
    in_protected: bool,
) -> Any:
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            clean_k = _scrub_text_with_re(k, None) if isinstance(k, str) else k
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                out[clean_k] = "<redacted>" if _is_nonempty_secret_value(v) else v
                continue
            child_protected = in_protected or (isinstance(k, str) and k in _PROTECTED_VALUE_KEYS)
            out[clean_k] = _scrub_node(
                v,
                identity_re=identity_re,
                in_protected=child_protected,
            )
        return out
    if isinstance(value, (list, tuple)):
        return [
            _scrub_node(v, identity_re=identity_re, in_protected=in_protected)
            for v in value
        ]
    if isinstance(value, str):
        return _scrub_text_with_re(value, None if in_protected else identity_re)
    return value


def scrub_host_info(value: Any, *, extra_tokens: tuple[str, ...] = (), scrub_identity: bool = True) -> Any:
    """Recursively scrub host paths, credentials, sensitive dict keys, and free-text host identity.

    Preserves dictionary schema keys and canonical ontology identifiers/enums (e.g. ``hw/dgx-spark``).
    """
    identity_re = _build_scrub_context(extra_tokens, scrub_identity)
    return _scrub_node(value, identity_re=identity_re, in_protected=False)
