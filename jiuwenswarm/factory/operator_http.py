"""Bounded, single-destination HTTP transport for Factory operator probes."""

import asyncio
from dataclasses import asdict, dataclass, field
import json
import os
import ssl
import subprocess
import sys

import httpx

from .agent_runtime import http_destination, valid_model_endpoint
from .operator_provenance import REVISION_HEADER, REVISION_SOURCE_HEADER, SERVICE_HEADER, full_revision
from .redact import sensitive

ACCESS_DEADLINE = 8
MODEL_DEADLINE = 310  # Includes the deployed bridge's queue plus its 300-second deadline.
MAX_RESPONSE_BYTES = 32768


class ProbeError(Exception):
    """A client failure with a fixed diagnostic code."""


@dataclass(frozen=True)
class ProbeResponse:
    status: int
    body: dict = field(default_factory=dict)
    revision: str | None = None
    revision_source: str | None = None
    service: str | None = None


async def _read(url, *, deadline, body, bearer, basic, unix_socket):
    destination = http_destination(url)
    if destination is None or (unix_socket and destination.netloc != 'localhost'):
        raise ProbeError('destination_invalid')
    if (bearer or basic) and not valid_model_endpoint(url):
        raise ProbeError('destination_invalid')

    tls_options = {}
    if destination.scheme == 'https' and (ca_file := os.environ.get('SSL_CERT_FILE')):
        try:
            tls_options['verify'] = ssl.create_default_context(cafile=ca_file)
        except (OSError, ValueError):
            raise ProbeError('tls_trust_configuration_invalid') from None
    headers = {'Accept-Encoding': 'identity'}
    if bearer:
        headers['Authorization'] = f'Bearer {bearer}'
    if basic:
        headers['Authorization'] = f'Basic {basic}'
    transport = httpx.AsyncHTTPTransport(uds=unix_socket, trust_env=False, retries=0, **tls_options)
    timeout = httpx.Timeout(deadline, connect=min(10, deadline))
    async with asyncio.timeout(deadline), httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False, timeout=timeout,
    ) as client:
        async with client.stream('POST' if body is not None else 'GET', url, headers=headers, json=body) as response:
            revision = response.headers.get(REVISION_HEADER)
            source = response.headers.get(REVISION_SOURCE_HEADER)
            service = response.headers.get(SERVICE_HEADER)
            if service not in {'cockpit.tailnet', 'studio.scheduler'}:
                service = None
            if not full_revision(revision):
                revision, source = None, None
            if source not in {'build_metadata', 'checkout_head/clean', 'checkout_head/modified',
                              'checkout_head/unavailable'}:
                source = None
            if response.status_code != 200:
                return ProbeResponse(response.status_code, revision=revision, revision_source=source, service=service)
            if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                raise ProbeError('invalid_response')
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ProbeError('response_too_large')
                data.extend(chunk)
            payload = json.loads(data)
            if not isinstance(payload, dict):
                raise ProbeError('invalid_response')
            return ProbeResponse(200, payload, revision, source, service)


def _tls_error_code(exc):
    pending = [exc]
    seen = set()
    code = None
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return 'tls_certificate_verification_failed'
        if isinstance(current, ssl.SSLError):
            code = 'tls_failed'
        pending.extend((current.__cause__, current.__context__))
    return code


async def _request_async(url, *, deadline, body=None, bearer=None, basic=None, unix_socket=None):
    try:
        return await _read(url, deadline=deadline, body=body, bearer=bearer, basic=basic, unix_socket=unix_socket)
    except (httpx.HTTPError, OSError) as exc:
        if code := _tls_error_code(exc):
            raise ProbeError(code) from None
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            raise ProbeError('route_timeout') from None
        if isinstance(exc, httpx.NetworkError):
            raise ProbeError('route_unreachable') from None
        if isinstance(exc, OSError):
            raise ProbeError('transport_failed') from None
        raise ProbeError('invalid_response') from None
    except (httpx.InvalidURL, ValueError, RecursionError):
        raise ProbeError('invalid_response') from None


def request(url, *, deadline=ACCESS_DEADLINE, body=None, bearer=None, basic=None, unix_socket=None):
    # A wall deadline in the parent also bounds DNS and the HTTP client's shutdown.
    # Keep credentials in the private input pipe and disable ambient TLS key logging.
    try:
        env = {name: value for name, value in os.environ.items()
               if name != 'SSLKEYLOGFILE' and not name.startswith(('COCKPIT_', 'FACTORY_'))
               and not sensitive(name.removesuffix('_FILE'), value)}
        result = subprocess.run(
            [sys.executable, '-m', __spec__.name],
            input=json.dumps(dict(url=url, deadline=deadline, body=body, bearer=bearer,
                                  basic=basic, unix_socket=unix_socket)),
            capture_output=True, text=True, timeout=deadline, check=False, env=env,
        )
    except subprocess.TimeoutExpired:
        raise ProbeError('route_timeout') from None
    except OSError:
        raise ProbeError('transport_failed') from None
    if result.returncode != 0:
        raise ProbeError('transport_failed')
    try:
        reply = json.loads(result.stdout)
        if 'error' in reply:
            raise ProbeError(reply['error'])
        return ProbeResponse(**reply)
    except (TypeError, ValueError, RecursionError):
        raise ProbeError('invalid_response') from None


if __name__ == '__main__':
    try:
        response = asyncio.run(_request_async(**json.load(sys.stdin)))
        print(json.dumps(asdict(response)))
    except ProbeError as exc:
        print(json.dumps({'error': str(exc)}))
