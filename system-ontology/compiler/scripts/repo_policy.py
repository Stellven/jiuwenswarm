"""Pure-stdlib repository URL / SCP / local-id whitelist policy for intent-compiler."""
import ipaddress
import re
from urllib.parse import unquote, urlsplit

RES_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]*\Z')
REPOSITORY_FIELD_PATHS = (
    ('anchors', 'engine', 'repository'),
    ('subject', 'engine', 'source'),
    ('subject', 'engine', 'repository'),
    ('source', 'repository'),
)
ORIGIN_URL_FIELD_PATH = ('workspace_resources', 'code_dir', 'origin_url')

_REMOTE_REPO_SCHEMES = frozenset({'http', 'https', 'ssh', 'git'})
_CTRL_RE = re.compile(r'[\x00-\x1f\x7f]')
_SAFE_HOST_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z')
_SCP_REPO_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._-]*@(\[[^\s\[\]]+\]|[^:\s\[\]]+):([^\s\\:?#]+)\Z')
SCP_TOKEN_RE = re.compile(
    r"""(?<![\w./+\\-])[A-Za-z0-9_][A-Za-z0-9._-]*@(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):(?![A-Za-z]:[/\\])[^\s"'\x60<>|\\,;)\]}:?#=([{]+"""
)
_REPO_ERR = (
    '{field} must be a remote repository URL (https://, http://, ssh://, git://, or user@host:path) '
    'or logical local://<id>; local host paths are not allowed '
    '(supply local checkouts or mirrors via --code-dir / code_dir).'
)


def strip_git_suffix(url):
    return re.sub(r'\.git$', '', str(url).rstrip('/'))


def _has_control_or_space(text):
    return bool(_CTRL_RE.search(text)) or any(ch.isspace() for ch in text)


def _valid_host(host, netloc=''):
    if not host:
        return False
    if '[' in netloc:
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False
    return bool(_SAFE_HOST_RE.match(host)) and '..' not in host


def _valid_repo_path(repo_path):
    cleaned = strip_git_suffix(repo_path) if repo_path else ''
    if not repo_path or repo_path.startswith('//') or not cleaned.strip('/'):
        return False
    decoded = repo_path
    for _ in range(8):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        if unquote(decoded) != decoded:
            return False
    decoded_clean = strip_git_suffix(decoded)
    if '//' in decoded or '\\' in decoded or _CTRL_RE.search(decoded) or not decoded_clean.strip('/'):
        return False
    return not any(seg in ('.', '..') for seg in (*repo_path.split('/'), *cleaned.split('/'), *decoded.split('/'), *decoded_clean.split('/')))


def is_scp_repository(value):
    """Return True for a valid SCP-style SSH repository spec (``user@host:path``)."""
    if not isinstance(value, str) or not value or _has_control_or_space(value) or '\\' in value or '://' in value:
        return False
    match = _SCP_REPO_RE.match(value)
    if not match:
        return False
    host, repo_path = match.group(1), match.group(2)
    if host.startswith('[') and host.endswith(']'):
        inner = host[1:-1]
        if '%' in inner:
            return False
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return False
    elif not _valid_host(host, host):
        return False
    return not repo_path.startswith(('~', '-')) and _valid_repo_path(repo_path)


def is_valid_repository(value, *, allow_local_id=True):
    """Positive whitelist for remote repository URLs, SCP SSH specs, and optional ``local://<id>``."""
    if not isinstance(value, str) or not value or _has_control_or_space(value) or '\\' in value:
        return False
    if value.startswith('local://'):
        return bool(allow_local_id and RES_ID_RE.match(value[len('local://'):]))
    if '://' in value:
        try:
            parsed = urlsplit(value)
            _ = parsed.port
        except ValueError:
            return False
        scheme = parsed.scheme.lower()
        if scheme not in _REMOTE_REPO_SCHEMES or not value.lower().startswith(f'{scheme}://'):
            return False
        if parsed.query or parsed.fragment or '?' in value or '#' in value or parsed.password is not None:
            return False
        if parsed.username is not None and (scheme != 'ssh' or not parsed.username or parsed.username.startswith('-')):
            return False
        return _valid_host(parsed.hostname, parsed.netloc) and _valid_repo_path(parsed.path)
    return is_scp_repository(value)


def _lookup_field(raw, path, *, error_cls=ValueError):
    node = raw
    for depth, key in enumerate(path[:-1]):
        child = node.get(key)
        if child is None:
            return False, None
        if not isinstance(child, dict):
            raise error_cls(f'{".".join(path[:depth + 1])} must be a JSON object.')
        node = child
    if path[-1] in node:
        return True, node[path[-1]]
    return False, None


def iter_repository_fields(raw, *, error_cls=ValueError):
    """Yield ``(dotted_field, value)`` for canonical repository fields, guarding non-dict containers."""
    if not isinstance(raw, dict):
        raise error_cls('request input must be a JSON object.')
    for path in REPOSITORY_FIELD_PATHS:
        found, value = _lookup_field(raw, path, error_cls=error_cls)
        if found:
            yield '.'.join(path), value


def check_repository_value(field, value, *, allow_local_id=True, error_cls=ValueError):
    """Enforce the positive repository whitelist; allow only ``None`` and ``''`` as omitted."""
    if value is None or value == '':
        return
    if not is_valid_repository(value, allow_local_id=allow_local_id):
        raise error_cls(_REPO_ERR.format(field=field))


def check_origin_url(field, value, *, error_cls=ValueError):
    """Validate a git ``origin_url`` (including after stripping ``.git``) and return the stripped form."""
    if value is None or value == '':
        return None
    check_repository_value(field, value, allow_local_id=False, error_cls=error_cls)
    stripped = strip_git_suffix(value)
    check_repository_value(field, stripped, allow_local_id=False, error_cls=error_cls)
    return stripped


def validate_request_repositories(raw=None, *, repo=None, repo_field='repo', error_cls=ValueError):
    """Validate optional top-level repo override, canonical repository fields, and ``origin_url``."""
    check_repository_value(repo_field, repo, error_cls=error_cls)
    if raw is not None:
        for field, value in iter_repository_fields(raw, error_cls=error_cls):
            check_repository_value(field, value, error_cls=error_cls)
        found, origin_url = _lookup_field(raw, ORIGIN_URL_FIELD_PATH, error_cls=error_cls)
        if found:
            check_origin_url('.'.join(ORIGIN_URL_FIELD_PATH), origin_url, error_cls=error_cls)
