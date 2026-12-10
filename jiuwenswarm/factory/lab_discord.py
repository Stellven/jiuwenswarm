"""Discord Incoming Webhook notifications for collected Factory Lab reports.

Pure standard-library notifier designed for zero external dependencies,
secret-safe configuration, durable idempotency, and fail-soft delivery so
Discord outages never block report ingestion or measurement indexing.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .store import FactoryError, NotFound, Store
from .lab_report_context import build_context, markdown_context

ENV_WEBHOOK_URL = 'FACTORY_LAB_DISCORD_WEBHOOK_URL'
ENV_WEBHOOK_FILE = 'FACTORY_LAB_DISCORD_WEBHOOK_FILE'
ENV_NOTIFY_ON = 'FACTORY_LAB_DISCORD_NOTIFY_ON'

NOTIFY_MODES = ('all', 'approved')
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_USERNAME = 'JiuwenSwarm Lab'
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
USER_AGENT = 'JiuwenSwarm-Lab-Notifier/1.0 (+https://github.com/Stellven/jiuwenswarm)'

DISCORD_HOSTS = frozenset({
    'discord.com',
    'discordapp.com',
    'canary.discord.com',
    'ptb.discord.com',
})
WEBHOOK_PATH_RE = re.compile(r'^/api(?:/v\d+)?/webhooks/\d+/[^/\s]+/?$')
WEBHOOK_TOKEN_RE = re.compile(r'(/api(?:/v\d+)?/webhooks/\d+/)([^/\s?]+)')

COLOR_PASS = 0x2ECC71
COLOR_FAIL = 0xE74C3C
COLOR_WARN = 0xF39C12


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truncate(text: str, limit: int) -> str:
    value = str(text or '')
    if len(value) <= limit:
        return value
    if limit <= 3:
        return value[:limit]
    return value[: limit - 3] + '...'


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def redact_webhook_url(text: str) -> str:
    """Replace Discord webhook tokens in URLs or error strings."""
    return WEBHOOK_TOKEN_RE.sub(r'\1<redacted>', str(text or ''))


def validate_webhook_url(url: str, *, allow_local: bool = False) -> str:
    cleaned = str(url or '').strip()
    if not cleaned:
        raise ValueError('Discord webhook URL is empty')
    parsed = urllib.parse.urlsplit(cleaned)
    host = (parsed.hostname or '').lower()
    if allow_local and parsed.scheme in ('http', 'https') and host in ('127.0.0.1', 'localhost', '::1'):
        return cleaned
    if parsed.scheme != 'https' or host not in DISCORD_HOSTS or not WEBHOOK_PATH_RE.match(parsed.path or ''):
        raise ValueError(
            f'Invalid Discord webhook URL ({redact_webhook_url(cleaned)}); '
            'expected https://discord.com/api/webhooks/<id>/<token>'
        )
    return cleaned


def _read_first_line(path: str | Path) -> str | None:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ValueError(f'Discord webhook file not found: {p}')
    for line in p.read_text(encoding='utf-8').splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith('#'):
            return stripped
    return None


def read_webhook_url(
    *,
    webhook_url: str | None = None,
    webhook_file: str | Path | None = None,
    env: dict[str, str] | None = None,
    allow_local: bool = False,
) -> str | None:
    """Resolve and validate a Discord webhook URL from explicit arg, file, or env."""
    env_map = os.environ if env is None else env
    raw = (webhook_url or '').strip() or None
    if raw is None and webhook_file:
        raw = _read_first_line(webhook_file)
    if raw is None:
        env_url = (env_map.get(ENV_WEBHOOK_URL) or '').strip()
        if env_url:
            raw = env_url
    if raw is None:
        env_file = (env_map.get(ENV_WEBHOOK_FILE) or '').strip()
        if env_file:
            raw = _read_first_line(env_file)
    if raw is None:
        return None
    return validate_webhook_url(raw, allow_local=allow_local)


def should_notify(collected: dict, notify_on: str = 'all') -> tuple[bool, str]:
    if notify_on not in NOTIFY_MODES:
        raise ValueError(f'Unsupported notify_on mode {notify_on!r}; expected one of {NOTIFY_MODES}')
    if collected.get('state') != 'reported':
        return False, f"state_not_reported:{collected.get('state')}"
    report = collected.get('report') if isinstance(collected.get('report'), dict) else {}
    valid = bool(collected.get('valid'))
    verdict = str(report.get('verdict') or ('invalid' if not valid else 'unknown'))
    if notify_on == 'approved':
        if valid and verdict == 'pass':
            return True, 'approved'
        return False, f'not_approved:valid={valid},verdict={verdict}'
    return True, 'report_collected'


def _format_metric_line(item: dict) -> str | None:
    if not isinstance(item, dict):
        return None
    metric = item.get('metric') or item.get('name')
    if not metric:
        return None
    value = item.get('value')
    unit = item.get('unit') or ''
    sample_note = ''
    if value is None and isinstance(item.get('samples'), list) and item['samples']:
        nums = [float(x) for x in item['samples'] if isinstance(x, (int, float)) and not isinstance(x, bool)]
        if nums:
            nums.sort()
            mid = len(nums) // 2
            value = nums[mid] if len(nums) % 2 == 1 else (nums[mid - 1] + nums[mid]) / 2.0
            sample_note = f' (median, n={len(nums)})'
    if isinstance(value, float):
        val_str = f'{value:.4g}'
    elif value is None:
        val_str = 'null'
    else:
        val_str = str(value)
    qual = []
    if item.get('arm'):
        qual.append(str(item['arm']))
    if item.get('workload') or item.get('request'):
        qual.append(str(item.get('workload') or item.get('request')))
    prefix = f"[{'/'.join(qual)}] " if qual else ''
    unit_suffix = f' {unit}' if unit else ''
    return f'- {prefix}`{metric}`: **{val_str}{unit_suffix}**{sample_note}'


def _summarize_checks(checks: list) -> str | None:
    if not isinstance(checks, list) or not checks:
        return None
    total = len(checks)
    passed = sum(1 for c in checks if isinstance(c, dict) and c.get('verdict') == 'pass')
    failed_names = [
        str(c.get('check') or c.get('id') or c.get('name') or c.get('test_id') or 'check')
        for c in checks
        if isinstance(c, dict) and c.get('verdict') not in ('pass', 'not_applicable')
    ]
    if failed_names:
        shown = ', '.join(failed_names[:5])
        extra = f' (+{len(failed_names) - 5} more)' if len(failed_names) > 5 else ''
        return _truncate(f'{passed}/{total} pass (non-pass: {shown}{extra})', 1000)
    return f'{passed}/{total} pass'


def build_embed(
    collected: dict,
    *,
    task_id: str,
    target_id: str | None = None,
    factory_run_id: str | None = None,
    run_id: str | None = None,
    report_sha256: str | None = None,
    report_context: dict | None = None,
) -> dict:
    """Build a Discord Embed payload summarizing a collected factory.lab-report/1."""
    report = collected.get('report') if isinstance(collected.get('report'), dict) else {}
    valid = bool(collected.get('valid'))
    verdict = str(report.get('verdict') or ('invalid' if not valid else 'unknown')).lower()
    outcome = str(report.get('outcome') or ('invalid' if not valid else 'unknown'))
    request_id = str(collected.get('request_id') or report.get('request_id') or 'unknown')
    contract_ref = report.get('contract')
    contract = str((contract_ref.get('id') if isinstance(contract_ref, dict) else contract_ref) or 'unknown')
    lab_task_id = str(report.get('lab_task_id') or contract or request_id)
    sha = str(report_sha256 or collected.get('report_sha256') or '')
    evidence_id = str(collected.get('evidence_id') or '')
    problems = [str(p) for p in _as_list(collected.get('problems') or report.get('problems')) if p]

    if not valid:
        color = COLOR_FAIL
        status_label = 'INVALID'
    elif verdict == 'pass':
        color = COLOR_PASS
        status_label = 'PASS (Approved)'
    elif verdict == 'fail':
        color = COLOR_FAIL
        status_label = 'FAIL'
    else:
        color = COLOR_WARN
        status_label = verdict.upper()

    summary_text = str(report.get('summary') or '').strip()
    if not summary_text and problems:
        summary_text = '; '.join(problems[:3])
    if not summary_text:
        summary_text = f'Lab report collected with outcome `{outcome}` and verdict `{verdict}`.'

    fields: list[dict] = [
        {'name': 'Verdict', 'value': _truncate(status_label, 256), 'inline': True},
        {'name': 'Report Valid', 'value': 'true' if valid else 'false', 'inline': True},
        {'name': 'Outcome', 'value': _truncate(outcome, 256), 'inline': True},
        {'name': 'Request ID', 'value': _truncate(f'`{request_id}`', 256), 'inline': True},
        {'name': 'Contract', 'value': _truncate(f'`{contract}`', 256), 'inline': True},
    ]

    context = report_context if report_context is not None else build_context(report)
    for label, key in (('Test target', 'subject'), ('Benchmarks / Test cases', 'benchmarks')):
        lines = (context.get('benchmark_summary') or context[key]) if key == 'benchmarks' else context[key]
        fields.append({'name': label, 'value': _truncate('\n'.join(lines), 1000), 'inline': False})

    lab_meta = report.get('lab') if isinstance(report.get('lab'), dict) else {}
    target_bits = []
    if target_id:
        target_bits.append(f'target=`{target_id}`')
    if lab_meta.get('profile'):
        target_bits.append(f"profile=`{lab_meta['profile']}`")
    if lab_meta.get('hardware') or lab_meta.get('host'):
        hw = lab_meta.get('hardware') or lab_meta.get('host')
        target_bits.append(f'hw=`{hw}`')
    if target_bits:
        fields.append({'name': 'Target / Hardware', 'value': _truncate(' | '.join(target_bits), 512), 'inline': True})

    lineage_bits = [f'task=`{task_id}`']
    if factory_run_id:
        lineage_bits.append(f'factory_run=`{factory_run_id}`')
    if run_id:
        lineage_bits.append(f'lab_run=`{run_id}`')
    fields.append({'name': 'Lineage', 'value': _truncate(' | '.join(lineage_bits), 1000), 'inline': False})

    metric_lines = []
    results = _as_list(report.get('results'))
    for item in results:
        line = _format_metric_line(item)
        if line:
            metric_lines.append(line)
        if len(metric_lines) >= 8:
            break
    if metric_lines:
        extra = len(results) - len(metric_lines)
        if extra > 0:
            metric_lines.append(f'- *... +{extra} more metrics in attached report*')
        fields.append({'name': 'Key Metrics', 'value': _truncate('\n'.join(metric_lines), 1000), 'inline': False})

    checks_summary = _summarize_checks(report.get('checks') or [])
    if checks_summary:
        fields.append({'name': 'Checks', 'value': checks_summary, 'inline': False})

    if problems:
        prob_lines = [f'- {_truncate(p, 180)}' for p in problems[:5]]
        if len(problems) > 5:
            prob_lines.append(f'- *... +{len(problems) - 5} more problems*')
        fields.append({'name': 'Problems', 'value': _truncate('\n'.join(prob_lines), 1000), 'inline': False})

    footer_bits = []
    if sha:
        footer_bits.append(f'report_sha256: {sha[:16]}')
    if evidence_id:
        footer_bits.append(f'evidence: {evidence_id}')
    footer_text = ' | '.join(footer_bits) or 'JiuwenSwarm Factory Lab'

    embed = {
        'title': _truncate(f'Lab Report {status_label} — {lab_task_id}', 256),
        'description': _truncate(summary_text, 1024),
        'color': color,
        'fields': fields[:25],
        'footer': {'text': _truncate(footer_text, 2048)},
        'timestamp': utc_now(),
    }
    # Discord also limits the sum of all embed text to 6000 characters.
    # https://docs.discord.com/developers/resources/message#embed-limits
    texts = [(embed, 'title'), (embed, 'description'), (embed['footer'], 'text')]
    texts += [(field, 'value') for field in embed['fields']]
    excess = sum(len(obj[key]) for obj, key in texts) + sum(len(f['name']) for f in embed['fields']) - 6000
    for obj, key in sorted(texts, key=lambda item: len(item[0][item[1]]), reverse=True):
        if excess <= 0:
            break
        reduction = min(excess, max(0, len(obj[key]) - 64))
        obj[key] = _truncate(obj[key], len(obj[key]) - reduction)
        excess -= reduction
    return embed


def _fallback_markdown(
    collected: dict,
    *,
    task_id: str,
    target_id: str | None = None,
    factory_run_id: str | None = None,
    run_id: str | None = None,
    report_sha256: str | None = None,
    report_context: dict | None = None,
) -> str:
    report = collected.get('report') if isinstance(collected.get('report'), dict) else {}
    request_id = str(collected.get('request_id') or report.get('request_id') or 'unknown')
    valid = bool(collected.get('valid'))
    verdict = str(report.get('verdict') or ('invalid' if not valid else 'unknown'))
    outcome = str(report.get('outcome') or 'unknown')
    lines = [
        f'# Lab Report — {request_id}',
        '',
        f'- **Task ID**: `{task_id}`',
        f'- **Request ID**: `{request_id}`',
        f'- **Valid**: `{valid}`',
        f'- **Verdict**: `{verdict}`',
        f'- **Outcome**: `{outcome}`',
    ]
    if target_id:
        lines.append(f'- **Target ID**: `{target_id}`')
    if factory_run_id:
        lines.append(f'- **Factory Run ID**: `{factory_run_id}`')
    if run_id:
        lines.append(f'- **Lab Run ID**: `{run_id}`')
    if report_sha256:
        lines.append(f'- **Report SHA-256**: `{report_sha256}`')
    context = report_context if report_context is not None else build_context(report)
    lines += ['', markdown_context(context)]
    if report.get('summary'):
        lines += ['', '## Summary', '', str(report['summary'])]
    results = _as_list(report.get('results'))
    if results:
        lines += ['', '## Results', '']
        for item in results:
            line = _format_metric_line(item)
            if line:
                lines.append(line)
    checks = _as_list(report.get('checks'))
    if checks:
        lines += ['', '## Checks', '']
        for chk in checks:
            if isinstance(chk, dict):
                cid = chk.get('id') or chk.get('name') or 'check'
                cv = chk.get('verdict', 'unknown')
                note = f" — {chk['note']}" if chk.get('note') else ''
                lines.append(f'- `{cid}`: **{cv}**{note}')
    problems = _as_list(collected.get('problems') or report.get('problems'))
    if problems:
        lines += ['', '## Problems', '']
        for prob in problems:
            lines.append(f'- {prob}')
    lines.append('')
    return '\n'.join(lines)


def _report_inputs(store, task_id, request_id, collected):
    """Read the retained package/evidence; never reconstruct identity from log text."""
    report = collected.get('report') if isinstance(collected.get('report'), dict) else {}
    body, package, files = report, {}, {}
    if store is None or not collected.get('valid'):
        return body, package, files
    try:
        aid = collected.get('report_artifact_id') or f'{request_id}:report.json'
        envelope = json.loads(store.artifact_bytes(task_id, aid))
        if isinstance(envelope, dict) and isinstance(envelope.get('body'), dict):
            body = envelope['body']
        package_id = body.get('package_id') or report.get('package_id')
        if package_id:
            candidate = json.loads(store.artifact_bytes(task_id, f'lab-package:{package_id}'))
            if isinstance(candidate, dict):
                package = candidate
    except (FactoryError, NotFound, OSError, ValueError, TypeError):
        pass
    for ref in _as_list(report.get('files')):
        if not isinstance(ref, dict):
            continue
        name, aid = ref.get('name'), ref.get('artifact_id')
        if not aid and name and ref.get('sha256'):
            aid = f"{request_id}:file:{ref['sha256'][:16]}:{name}"
        size = ref.get('size', 0)
        if name and aid and type(size) is int and 0 <= size <= 512 * 1024:
            try:
                files[name] = store.artifact_bytes(task_id, aid)
            except (FactoryError, NotFound, OSError):
                continue
    return body, package, files


def render_markdown_attachment(
    store: Store | None,
    *,
    task_id: str,
    request_id: str,
    collected: dict,
    target_id: str | None = None,
    factory_run_id: str | None = None,
    run_id: str | None = None,
    report_sha256: str | None = None,
    report_context: dict | None = None,
    report_inputs: tuple | None = None,
) -> tuple[str, bytes]:
    """Render a readable Markdown attachment from Store artifacts with safe fallback."""
    safe_req = re.sub(r'[^A-Za-z0-9._-]+', '_', request_id)[:80] or 'report'
    filename = f'lab-report-{safe_req}.md'
    body, package, files = report_inputs or _report_inputs(store, task_id, request_id, collected)
    context = report_context if report_context is not None else build_context(body, package, files)
    markdown_text = None
    if collected.get('valid') and package:
        try:
            from . import lab_report_markdown
            markdown_text = lab_report_markdown.render(body, package, files, receipt=collected)
        except Exception:  # noqa: BLE001
            markdown_text = None
    if not markdown_text:
        markdown_text = _fallback_markdown(
            collected, task_id=task_id, target_id=target_id, factory_run_id=factory_run_id,
            run_id=run_id, report_sha256=report_sha256, report_context=context,
        )

    raw = markdown_text.encode('utf-8')
    if len(raw) > MAX_ATTACHMENT_BYTES:
        note = b'\n\n<!-- Truncated for Discord attachment size limit -->\n'
        raw = raw[: MAX_ATTACHMENT_BYTES - len(note)].decode('utf-8', errors='ignore').encode('utf-8') + note
    return filename, raw


def _encode_multipart(payload: dict, attachment: tuple[str, bytes]) -> tuple[bytes, str]:
    boundary = f'----JiuwenSwarmLab{uuid.uuid4().hex}'
    filename, file_bytes = attachment
    safe_name = filename.replace('"', '').replace('\r', '').replace('\n', '')
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    parts = [
        f'--{boundary}\r\n'.encode('ascii'),
        b'Content-Disposition: form-data; name="payload_json"\r\n',
        b'Content-Type: application/json; charset=utf-8\r\n\r\n',
        payload_bytes,
        b'\r\n',
        f'--{boundary}\r\n'.encode('ascii'),
        f'Content-Disposition: form-data; name="files[0]"; filename="{safe_name}"\r\n'.encode('utf-8'),
        b'Content-Type: text/markdown; charset=utf-8\r\n\r\n',
        file_bytes,
        b'\r\n',
        f'--{boundary}--\r\n'.encode('ascii'),
    ]
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def _with_wait_query(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if not any(k == 'wait' for k, _ in params):
        params.append(('wait', 'true'))
    return urllib.parse.urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urllib.parse.urlencode(params),
        parsed.fragment,
    ))


def post_webhook(
    webhook_url: str,
    payload: dict,
    *,
    attachment: tuple[str, bytes] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """POST a Discord webhook message (JSON or multipart with file attachment)."""
    target_url = _with_wait_query(webhook_url)
    if attachment is not None:
        body, content_type = _encode_multipart(payload, attachment)
    else:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        content_type = 'application/json; charset=utf-8'

    headers = {
        'Content-Type': content_type,
        'User-Agent': USER_AGENT,
        'Accept': 'application/json',
    }

    last_exc: Exception | None = None
    for attempt in range(2):
        req = urllib.request.Request(target_url, data=body, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
                parsed = None
                if raw:
                    try:
                        parsed = json.loads(raw.decode('utf-8'))
                    except (UnicodeDecodeError, ValueError):
                        parsed = None
                return {
                    'http_status': resp.status,
                    'message_id': str(parsed['id']) if isinstance(parsed, dict) and parsed.get('id') else None,
                    'channel_id': str(parsed['channel_id']) if isinstance(parsed, dict) and parsed.get('channel_id') else None,
                }
        except urllib.error.HTTPError as exc:
            err_body = ''
            try:
                err_body = exc.read().decode('utf-8', errors='replace')
            except OSError:
                pass
            if exc.code == 429 and attempt == 0:
                retry_after = 1.0
                header_val = exc.headers.get('Retry-After') if exc.headers else None
                if header_val:
                    try:
                        retry_after = float(header_val)
                    except ValueError:
                        pass
                else:
                    try:
                        data = json.loads(err_body)
                        if isinstance(data, dict) and data.get('retry_after') is not None:
                            retry_after = float(data['retry_after'])
                    except (TypeError, ValueError):
                        pass
                time.sleep(max(0.05, min(retry_after, timeout_s, 5.0)))
                continue
            detail = _truncate(redact_webhook_url(err_body), 240)
            last_exc = RuntimeError(f'Discord webhook HTTP {exc.code}: {detail or exc.reason}')
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = RuntimeError(f'Discord webhook transport error: {redact_webhook_url(exc)}')
            break

    assert last_exc is not None
    raise last_exc


@dataclass
class DiscordWebhookConfig:
    webhook_url: str | None = None
    notify_on: str = 'all'
    attach_markdown: bool = True
    timeout_s: float = DEFAULT_TIMEOUT_S
    username: str = DEFAULT_USERNAME
    enabled: bool = True
    configuration_error: str | None = None

    @classmethod
    def optional(cls, *, log=None, **sources) -> 'DiscordWebhookConfig':
        """Optional service configuration must never prevent Lab startup."""
        try:
            return cls.from_sources(**sources)
        except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
            # Do not echo invalid values: a misplaced secret need not look like a URL.
            diagnostic = ('Discord notifications disabled: invalid or unreadable optional configuration; '
                          'check webhook_url_file, notify_on and timeout_s')
            (log or (lambda message: print(message, file=sys.stderr)))(diagnostic)
            return cls(enabled=False, configuration_error=diagnostic)

    @classmethod
    def from_sources(
        cls,
        *,
        config_block: dict | None = None,
        config_dir: Path | None = None,
        webhook_url: str | None = None,
        webhook_file: str | Path | None = None,
        notify_on: str | None = None,
        attach_markdown: bool | None = None,
        timeout_s: float | None = None,
        username: str | None = None,
        env: dict[str, str] | None = None,
        allow_local: bool = False,
    ) -> 'DiscordWebhookConfig':
        if config_block is not None and not isinstance(config_block, dict):
            raise TypeError('Discord configuration must be an object')
        block = dict(config_block or {})
        for key in ('webhook_url_file', 'webhook_file'):
            if block.get(key):
                path = Path(block[key]).expanduser()
                block[key] = path if path.is_absolute() or config_dir is None else config_dir / path
        env_map = os.environ if env is None else env
        enabled = bool(block.get('enabled', True))
        eff_notify = (
            notify_on
            or block.get('notify_on')
            or (env_map.get(ENV_NOTIFY_ON) or '').strip()
            or 'all'
        )
        if eff_notify not in NOTIFY_MODES:
            raise ValueError(f'Invalid Discord notify_on mode {eff_notify!r}; expected one of {NOTIFY_MODES}')
        eff_attach = (
            bool(attach_markdown)
            if attach_markdown is not None
            else bool(block.get('attach_markdown', True))
        )
        eff_timeout = float(timeout_s if timeout_s is not None else block.get('timeout_s', DEFAULT_TIMEOUT_S))
        if not math.isfinite(eff_timeout) or eff_timeout <= 0:
            raise ValueError('Discord webhook timeout_s must be finite and positive')
        eff_username = str(username or block.get('username') or DEFAULT_USERNAME)
        eff_url: str | None = None
        if enabled:
            eff_url = read_webhook_url(
                webhook_url=webhook_url,
                webhook_file=webhook_file or block.get('webhook_url_file') or block.get('webhook_file'),
                env=env_map,
                allow_local=allow_local,
            )
        return cls(
            webhook_url=eff_url,
            notify_on=eff_notify,
            attach_markdown=eff_attach,
            timeout_s=eff_timeout,
            username=eff_username,
            enabled=enabled and bool(eff_url),
        )


class DiscordReportNotifier:
    """Durable, idempotent, fail-soft Discord webhook notifier for Lab reports."""

    def __init__(self, config: DiscordWebhookConfig, *, state_file: Path | None = None):
        self.config = config
        self.state_file = state_file
        self._lock = threading.RLock()
        self._sent: dict[str, dict] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled and self.config.webhook_url)

    @property
    def destination_id(self) -> str:
        # Persist a fingerprint, never a webhook credential.
        return hashlib.sha256((self.config.webhook_url or '').encode()).hexdigest()

    @property
    def delivery_key(self) -> str:
        settings = [self.destination_id, self.config.notify_on, self.config.attach_markdown, self.config.username]
        return hashlib.sha256(json.dumps(settings).encode()).hexdigest()

    def status_summary(self, *, include_redacted_url: bool = False) -> dict:
        summary = {
            'enabled': self.enabled,
            'notify_on': self.config.notify_on,
            'attach_markdown': self.config.attach_markdown,
            'webhook_configured': bool(self.config.webhook_url),
        }
        if include_redacted_url:
            summary['webhook_url'] = redact_webhook_url(self.config.webhook_url) if self.config.webhook_url else None
        if self.config.configuration_error:
            summary['configuration_error'] = self.config.configuration_error
        return summary

    def _load_state(self) -> None:
        if self.state_file is None or not self.state_file.is_file():
            return
        data = json.loads(self.state_file.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('notifications'), dict):
            raise ValueError('Invalid Discord notification receipt ledger')
        self._sent.update(data['notifications'])

    @contextmanager
    def _ledger_lock(self):
        """Serialize check/send/save across Manager threads and collector processes."""
        if not self._lock.acquire(timeout=self.config.timeout_s):
            raise TimeoutError('Discord notification ledger is busy')
        try:
            if self.state_file is None:
                yield
                return
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.state_file.with_suffix(self.state_file.suffix + '.lock')
            with lock_path.open('a+b') as lock:
                deadline = time.monotonic() + self.config.timeout_s
                while True:
                    try:
                        if os.name == 'nt':
                            import msvcrt
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except (BlockingIOError, PermissionError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError('Discord notification ledger is busy') from None
                        time.sleep(0.05)
                self._load_state()
                yield
        finally:
            self._lock.release()

    def _save_state(self) -> None:
        if self.state_file is None:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(self.state_file.suffix + '.tmp')
        with tmp.open('w', encoding='utf-8') as out:
            json.dump({'schema': 'factory.lab-discord-receipts/1', 'notifications': self._sent}, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(self.state_file)
        if hasattr(os, 'O_DIRECTORY'):
            fd = os.open(self.state_file.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _receipt_key(self, task_id: str, request_id: str, report_sha256: str) -> str:
        return f'{self.destination_id}:{task_id}:{request_id}:{report_sha256}'

    def notify_report(
        self,
        collected: dict,
        *,
        task_id: str,
        store: Store | None = None,
        target_id: str | None = None,
        factory_run_id: str | None = None,
        run_id: str | None = None,
        report_sha256: str | None = None,
        force: bool = False,
    ) -> dict:
        """Send a Discord webhook notification for a collected report; never raises on delivery errors."""
        if not self.enabled:
            return {'status': 'disabled'}

        report = collected.get('report') if isinstance(collected.get('report'), dict) else {}
        request_id = str(collected.get('request_id') or report.get('request_id') or 'unknown')
        sha = str(report_sha256 or collected.get('report_sha256') or 'no-sha')
        key = self._receipt_key(task_id, request_id, sha)
        try:
            if store is not None:
                # LabManager.report's report_sha256 hashes the body, not the stored envelope.
                # Every notification path uses the persisted artifact digest instead.
                artifact_id = collected.get('report_artifact_id') or f'{request_id}:report.json'
                sha = store.read_artifact(task_id, artifact_id)['sha256']
                key = self._receipt_key(task_id, request_id, sha)
            send_it, reason = should_notify(collected, self.config.notify_on)
            if not send_it:
                return {'status': 'skipped', 'reason': reason, 'notify_on': self.config.notify_on}

            with self._ledger_lock():
                existing = self._sent.get(key)
                if not force and existing and existing.get('status') == 'sent':
                    return dict(existing, status='already_sent')

                inputs = _report_inputs(store, task_id, request_id, collected)
                context = build_context(*inputs)
                embed = build_embed(
                    collected,
                    task_id=task_id,
                    target_id=target_id,
                    factory_run_id=factory_run_id,
                    run_id=run_id,
                    report_sha256=sha,
                    report_context=context,
                )
                payload = {
                    'username': self.config.username,
                    'embeds': [embed],
                    'allowed_mentions': {'parse': []},
                }
                attachment = None
                if self.config.attach_markdown:
                    attachment = render_markdown_attachment(
                        store,
                        task_id=task_id,
                        request_id=request_id,
                        collected=collected,
                        target_id=target_id,
                        factory_run_id=factory_run_id,
                        run_id=run_id,
                        report_sha256=sha,
                        report_context=context, report_inputs=inputs,
                    )

                resp = post_webhook(
                    self.config.webhook_url,
                    payload,
                    attachment=attachment,
                    timeout_s=self.config.timeout_s,
                )
                receipt = {
                    'status': 'sent',
                    'sent_at': utc_now(),
                    'notify_on': self.config.notify_on,
                    'reason': reason,
                    'request_id': request_id,
                    'task_id': task_id,
                    'report_sha256': sha,
                    'http_status': resp.get('http_status'),
                    'message_id': resp.get('message_id'),
                    'channel_id': resp.get('channel_id'),
                    'destination_id': self.destination_id,
                    'attachment_name': attachment[0] if attachment else None,
                }
                self._sent[key] = receipt
                try:
                    self._save_state()
                except OSError as exc:
                    receipt['state_warning'] = redact_webhook_url(f'Failed to persist receipt: {exc}')
            return dict(receipt)
        except Exception as exc:  # noqa: BLE001
            return {
                'status': 'failed',
                'attempted_at': utc_now(),
                'notify_on': self.config.notify_on,
                'request_id': request_id,
                'task_id': task_id,
                'report_sha256': sha,
                'error': redact_webhook_url(str(exc)),
            }


def stored_report(store: Store, task_id: str, request_id: str) -> dict:
    """Read the immutable report and its authoritative digest for all notification paths."""
    obs = store.read(task_id, f'{request_id}:report')
    artifact_id = f'{request_id}:report.json'
    sha = store.read_artifact(task_id, artifact_id)['sha256']
    envelope = json.loads(store.artifact_bytes(task_id, artifact_id))
    body = envelope.get('body') if isinstance(envelope, dict) else None
    values = obs['values']
    return {
        'request_id': request_id, 'state': 'reported', 'published': True,
        'valid': bool(values.get('valid')), 'problems': list(values.get('problems') or []),
        'evidence_id': obs['obs_id'], 'report': dict(body if isinstance(body, dict) else {}, **values),
        'report_message_id': envelope.get('id'),
        'report_artifact_id': artifact_id, 'report_sha256': sha,
        'report_message_id': envelope.get('id') if isinstance(envelope, dict) else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--webhook-file', type=Path, help='Private file containing the Discord webhook URL')
    parser.add_argument('--notify-on', choices=NOTIFY_MODES, default='all')
    parser.add_argument('--no-attach-markdown', action='store_true')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument('--allow-local', action='store_true', help='Allow loopback HTTP webhook URLs for local testing')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--test-message', help='Send a one-shot plain test message to verify webhook connectivity')
    mode.add_argument('--home', type=Path, help='Factory Store home containing a stored Lab report to notify')
    parser.add_argument('--task-id', help='Factory task_id (required with --home)')
    parser.add_argument('--request-id', help='Lab request_id (required with --home)')
    parser.add_argument('--force', action='store_true', help='Bypass idempotency ledger and resend')
    args = parser.parse_args(argv)

    cfg = DiscordWebhookConfig.optional(
        webhook_file=args.webhook_file,
        notify_on=args.notify_on,
        attach_markdown=not args.no_attach_markdown,
        timeout_s=args.timeout,
        allow_local=args.allow_local,
    )
    if not cfg.enabled or not cfg.webhook_url:
        print(json.dumps({'status': 'disabled', 'error': 'No Discord webhook URL configured'}), file=sys.stderr)
        return 2

    if args.test_message:
        resp = post_webhook(
            cfg.webhook_url,
            {'username': cfg.username, 'content': _truncate(args.test_message, 1900), 'allowed_mentions': {'parse': []}},
            timeout_s=cfg.timeout_s,
        )
        print(json.dumps({'status': 'sent', **resp}))
        return 0

    if not args.task_id or not args.request_id:
        parser.error('--task-id and --request-id are required with --home')

    with Store(args.home) as store:
        collected = stored_report(store, args.task_id, args.request_id)
        notifier = DiscordReportNotifier(cfg, state_file=args.home / 'discord-notifications.json')
        result = notifier.notify_report(
            collected,
            task_id=args.task_id,
            store=store,
            force=args.force,
        )
    print(json.dumps(result))
    return 0 if result.get('status') in ('sent', 'already_sent', 'skipped') else 1


if __name__ == '__main__':
    raise SystemExit(main())
