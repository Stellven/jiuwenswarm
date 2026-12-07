"""Shared security, repository URL & revision validation, and host-info scrubbing helpers.

Pure Python standard library; zero third-party dependencies.
"""
from __future__ import annotations

import getpass
import hashlib
import ipaddress
import os
import re
import socket
from typing import Any
from urllib.parse import unquote, urlparse

# Positive whitelist for remote git repositories + logical local://<id> identifiers.
_LOCAL_LOGICAL_RE = re.compile(r"^local://([a-z0-9][a-z0-9-]*)$")
_SCP_GIT_RE = re.compile(
    r"^(?:git|ssh)@([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):([A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)$"
)
_ALLOWED_SCHEMES = frozenset({"https", "ssh", "git"})
_ALLOWED_SSH_USERS = frozenset({"git", "ssh"})
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DNS_TLD_RE = re.compile(r"^(?:[a-z]{2,}|xn--[a-z0-9-]+)$")
_FORBIDDEN_TLDS = frozenset({"localhost", "localdomain", "local", "internal"})
_NAT64_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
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

_RELATIVE_PATH_RE = re.compile(r"^(?:\.\.?[/\\]|/|\\|[A-Za-z]:)")

_SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:sk-|ghp_|gho_|github_pat_|glpat-)[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(?:https?|ssh|git)://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"(?i)https?://[^/\s:@]+@"),
    re.compile(
        r"""(?ix)(?:access_token|refresh_token|id_token|api_key|password|secret|token)["']?\s*[:=]\s*["']?[A-Za-z0-9_./+-]{12,}"""
    ),
)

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
    "target", "target_spec", "spec_id", "select_target", "model", "hardware", "environment",
    "pool", "default_pool", "pool_kind", "profile", "mode", "freedom", "safety_bar",
    "unit", "unit_basis", "memory_candidate", "memory_limit", "context_length",
    "status", "resolution", "provenance_class", "source_ref", "repository", "engine_repo",
    "revision", "sha256", "plan_sha256", "target_sha256", "task_input_sha256", "config_name",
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


def _validate_remote_host(host: str) -> tuple[bool, str]:
    low = host.strip().lower().rstrip(".")
    if not low:
        return False, "repository URL has an empty host"
    if low == "localhost":
        return False, "localhost repository URLs are forbidden; use a remote git URL or local://<id>"
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        ip = None
    if ip is not None:
        if (
            not ip.is_global or ip.is_loopback or ip.is_private
            or ip.is_link_local or ip.is_unspecified or ip.is_multicast
        ):
            return False, "non-global, loopback, private, or link-local IP repository hosts are forbidden"
        if isinstance(ip, ipaddress.IPv6Address) and any(ip in net for net in _NAT64_NETS):
            return False, "NAT64 IPv6 repository hosts are forbidden"
        return True, ""

    # Strict DNS label check + alphabetic/punycode TLD blocks alternate IPv4 encodings
    # (octal 0177.0.0.1, hex 0x7f.0.0.1, shorthand 127.1 / 169.254.43518) and empty labels (a..b.com).
    labels = low.split(".")
    if len(labels) < 2 or len(low) > 253:
        return False, "repository URL host must be a fully qualified remote domain name"
    if any(not _DNS_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False, "repository URL host contains an invalid DNS label"
    tld = labels[-1]
    if tld in _FORBIDDEN_TLDS:
        return False, f"local/internal domain '.{tld}' is forbidden in repository URLs"
    if not _DNS_TLD_RE.fullmatch(tld):
        return False, "repository URL host must end with a valid alphabetic or punycode TLD"
    return True, ""


def _has_bad_segments(path: str) -> bool:
    decoded = unquote(unquote(path))
    if "\\" in decoded or _has_control_char(decoded):
        return True
    segments = [seg for seg in decoded.split("/") if seg]
    return not segments or any(seg in (".", "..") for seg in segments)


def validate_repository_url(url: str) -> tuple[bool, str]:
    """Return ``(ok, reason)`` checking ``url`` against the positive remote URL whitelist.

    Allows ``https://``, ``ssh://`` (passwordless ``git``/``ssh`` user only), ``git://``,
    SCP-style ``git@host:owner/repo``, and logical ``local://<slug>`` identifiers.
    Rejects local/relative paths, control characters, query/fragment strings, invalid ports,
    percent-encoded traversal, embedded tokens/passwords, alternate IPv4 encodings, NAT64,
    and loopback/private/link-local hosts.
    """
    if not isinstance(url, str) or not url.strip():
        return False, "repository must be a non-empty string"
    if _has_control_char(url):
        return False, "repository URL must not contain control characters"
    cleaned = url.strip()
    if any(ch.isspace() for ch in cleaned):
        return False, "repository URL must not contain whitespace"
    if "\\" in cleaned:
        return False, "repository URL must not contain backslashes or local Windows paths"
    if cleaned.lower().startswith("file:"):
        return False, "file: URIs are forbidden in repository fields; use a remote git URL or local://<id>"

    if _LOCAL_LOGICAL_RE.fullmatch(cleaned):
        return True, ""

    m_scp = _SCP_GIT_RE.fullmatch(cleaned)
    if m_scp:
        ok_host, host_reason = _validate_remote_host(m_scp.group(1))
        if not ok_host:
            return False, host_reason
        if _has_bad_segments(m_scp.group(2)):
            return False, "repository path must not contain '.' or '..' traversal segments"
        return True, ""

    if _RELATIVE_PATH_RE.match(cleaned) or "://" not in cleaned:
        return False, (
            "local or relative repository paths are forbidden; expected https://, ssh://, git://, "
            "git@host:owner/repo, or local://<id>"
        )

    try:
        parsed = urlparse(cleaned)
        host = parsed.hostname or ""
        _ = parsed.port
    except ValueError:
        return False, "malformed repository URL or invalid port"

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return False, f"unsupported repository scheme '{parsed.scheme}'; allowed: https, ssh, git, local://<id>"
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        return False, "repository URL must not contain query strings or fragments"
    if parsed.password is not None:
        return False, "repository URL must not contain embedded credentials"
    if scheme in ("https", "git") and parsed.username is not None:
        return False, "repository URL must not contain embedded username or token credentials"
    if scheme == "ssh" and parsed.username is not None and parsed.username not in _ALLOWED_SSH_USERS:
        return False, "ssh:// repository URLs only allow passwordless 'git' or 'ssh' username"
    ok_host, host_reason = _validate_remote_host(host)
    if not ok_host:
        return False, host_reason
    if _has_bad_segments(parsed.path):
        return False, "repository URL must contain a clean non-empty path without '.' or '..'"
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
    """Return True when ``text`` is a whitelisted, secret-free passwordless ``git@`` or ``ssh://`` URL."""
    if not isinstance(text, str):
        return False
    s = text.strip()
    if not (s.startswith("git@") or s.startswith("ssh@") or s.lower().startswith("ssh://")):
        return False
    if has_secret_pattern(s):
        return False
    return validate_repository_url(s)[0]


def find_host_paths(text: str) -> list[str]:
    """Return all host path spans matched in ``text``."""
    if not isinstance(text, str) or not text:
        return []
    return [m.group(0) for m in HOST_PATH_RE.finditer(text)]


def contains_host_path(value: Any) -> bool:
    """Recursively return True if any string key or leaf inside ``value`` matches ``HOST_PATH_RE``."""
    if isinstance(value, str):
        return bool(find_host_paths(value))
    if isinstance(value, dict):
        return any(contains_host_path(k) or contains_host_path(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_host_path(v) for v in value)
    return False


def _runtime_identity_tokens() -> tuple[str, ...]:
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
        low = tok.lower()
        if len(tok) >= 4 and low not in _GENERIC_IDENTITY_NAMES and low not in seen:
            seen.add(low)
            tokens.append(tok)
    return tuple(tokens)


def scrub_text(text: str, *, extra_tokens: tuple[str, ...] = (), scrub_identity: bool = True) -> str:
    """Scrub host filesystem paths, secrets, and standalone OS username/hostname tokens from ``text``."""
    out = HOST_PATH_RE.sub("<local-path>", text)
    for pat in _SECRET_PATTERNS:
        if "://" in pat.pattern:
            out = pat.sub(lambda m: m.group(0).split("://", 1)[0] + "://<redacted>@", out)
        else:
            out = pat.sub("<redacted>", out)
    tokens = list(extra_tokens)
    if scrub_identity:
        tokens.extend(_runtime_identity_tokens())
    for tok in tokens:
        if tok and len(tok) >= 4:
            out = re.sub(
                rf"(?<![A-Za-z0-9_./-]){re.escape(tok)}(?![A-Za-z0-9_./-])",
                "<host-id>",
                out,
                flags=re.IGNORECASE,
            )
    return out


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
    extra_tokens: tuple[str, ...],
    scrub_identity: bool,
    in_protected: bool,
) -> Any:
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            clean_k = scrub_text(k, scrub_identity=False) if isinstance(k, str) else k
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                out[clean_k] = "<redacted>" if _is_nonempty_secret_value(v) else v
                continue
            child_protected = in_protected or (isinstance(k, str) and k in _PROTECTED_VALUE_KEYS)
            out[clean_k] = _scrub_node(
                v,
                extra_tokens=extra_tokens,
                scrub_identity=scrub_identity,
                in_protected=child_protected,
            )
        return out
    if isinstance(value, (list, tuple)):
        return [
            _scrub_node(v, extra_tokens=extra_tokens, scrub_identity=scrub_identity, in_protected=in_protected)
            for v in value
        ]
    if isinstance(value, str):
        if in_protected:
            return scrub_text(value, scrub_identity=False)
        return scrub_text(value, extra_tokens=extra_tokens, scrub_identity=scrub_identity)
    return value


def scrub_host_info(value: Any, *, extra_tokens: tuple[str, ...] = (), scrub_identity: bool = True) -> Any:
    """Recursively scrub host paths, credentials, sensitive dict keys, and free-text host identity.

    Preserves dictionary schema keys and canonical ontology identifiers/enums (e.g. ``hw/dgx-spark``).
    """
    return _scrub_node(value, extra_tokens=extra_tokens, scrub_identity=scrub_identity, in_protected=False)
