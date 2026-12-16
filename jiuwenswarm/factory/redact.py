"""Sanitize credential fields and embedded secrets without hiding engine metrics."""
from functools import lru_cache
import os
import re

SECRET_PATTERNS = [
    re.compile(rb'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
    re.compile(rb'(?i)bearer\s+[A-Za-z0-9._-]{16,}'),
    re.compile(rb'(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}'),
    re.compile(rb'(?<![\w.+-])[A-Za-z0-9_+.-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}(?![\w.-])'),
    re.compile(rb'''(?ix)(?:access_token|refresh_token|id_token|api_key|password|secret|(?<!per_)token)["']?\s*[:=]\s*["']?(?![0-9.]+(?:[^A-Za-z0-9_./+-]|$))[A-Za-z0-9_./+-]{16,}'''),
    re.compile(rb'(?i)(?:state|code|code_challenge)=[A-Za-z0-9_%-]{12,}'),
]
# Exact necessary conditions for each pattern above, in the same order. A
# pattern can only match when its guard holds, and '<redacted>' cannot create a
# guard literal, so skipping a pattern whose guard fails never changes output.
# The token rule is checked on lowercased bytes as a case-sensitive pattern,
# which is equivalent to the (?i) rule and much faster than scanning it.
_TOKEN_LOWER = re.compile(rb'''(?:access_token|refresh_token|id_token|api_key|password|secret|(?<!per_)token)["']?\s*[:=]\s*["']?(?![0-9.]+(?:[^a-z0-9_./+-]|$))[a-z0-9_./+-]{16,}''')
_GUARDS = (
    lambda data, lower: b'eyJ' in data,
    lambda data, lower: b'bearer' in lower,
    lambda data, lower: b'sk-' in data,
    lambda data, lower: b'@' in data,
    lambda data, lower: _TOKEN_LOWER.search(lower) is not None,
    lambda data, lower: b'state=' in lower or b'code=' in lower or b'code_challenge=' in lower,
)
CREDENTIAL_KEY = re.compile(r'(?i)(?:^|_)(access_token|refresh_token|id_token|api_key|authorization|password|secret|auth_json|private_key|credential)$')


def sensitive(key, value):
    return bool(CREDENTIAL_KEY.search(key) or
                (key.lower().endswith('_token') and isinstance(value, str)
                 and re.fullmatch(r'[A-Za-z0-9_./+\-=]{20,}', value)))


def _environment_secrets():
    return tuple(value.encode() for key, value in os.environ.items() if value and sensitive(key, value))


def _scrub_bytes(data, secrets):
    lower = data.lower()
    for pattern, guard in zip(SECRET_PATTERNS, _GUARDS):
        if guard(data, lower):
            data = pattern.sub(b'<redacted>', data)
    for secret in secrets:
        data = data.replace(secret, b'<redacted>')
    return data


def contains_secret(data):
    """True when any SECRET_PATTERNS entry matches data (bytes)."""
    lower = data.lower()
    return any(guard(data, lower) and pattern.search(data) for pattern, guard in zip(SECRET_PATTERNS, _GUARDS))


def scrub_bytes(data):
    return _scrub_bytes(data, _environment_secrets())


def sanitize(value, *, extra_secrets=(), encoding_errors='strict'):
    secrets = _environment_secrets() + tuple(secret.encode() for secret in extra_secrets if secret)

    @lru_cache(maxsize=4096)
    def short_text(text):
        return clean_text(text)

    def clean_text(text):
        return _scrub_bytes(text.encode(errors=encoding_errors), secrets).decode()

    def clean(item):
        if isinstance(item, dict):
            return {short_text(str(k)): '<redacted>' if sensitive(str(k), v)
                    else clean(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(v) for v in item]
        if isinstance(item, str):
            return short_text(item) if len(item) <= 1024 else clean_text(item)
        return item

    return clean(value)
