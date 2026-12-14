"""Retry Factory model calls without replaying an agent turn or its tools."""
from __future__ import annotations

import asyncio
import math
import os

import httpx
import openai

TRANSIENT_TRANSPORT = 'transient_transport'


class TransientTransportError(RuntimeError):
    """A model call exhausted its transport retry budget."""


def is_transient_transport(exc):
    """Classify structured provider errors, including causes wrapped by openJiuwen."""
    while exc is not None:
        if isinstance(exc, (TimeoutError, ConnectionResetError, httpx.TimeoutException,
                            httpx.RemoteProtocolError, openai.APIConnectionError)):
            return True
        if isinstance(exc, (openai.APIStatusError, httpx.HTTPStatusError)):
            status = exc.response.status_code
            return status in {429, 502, 503, 504} or (
                isinstance(exc, openai.InternalServerError) and 500 <= status < 600)
        exc = exc.__cause__
    return False


async def retry_model_call(call):
    try:
        retries = max(0, int(os.getenv('FACTORY_TRANSPORT_MAX_RETRIES', '4')))
    except ValueError:
        retries = 4
    try:
        delay = float(os.getenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '1.0'))
        if not math.isfinite(delay) or delay < 0:
            delay = 1.0
    except ValueError:
        delay = 1.0

    for attempt in range(retries + 1):
        try:
            return await call()
        except Exception as exc:
            if not is_transient_transport(exc):
                raise
            if attempt == retries:
                raise TransientTransportError(
                    f'Model bridge unavailable after {attempt + 1} call(s): {exc}') from exc
            await asyncio.sleep(delay)
            delay *= 2
