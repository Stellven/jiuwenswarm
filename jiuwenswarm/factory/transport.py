"""Retry Factory model calls without replaying an agent turn or its tools."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import uuid

import httpx
import openai

from .scheduler_progress import CLIENT_REQUEST_HEADER, active as scheduler_progress

TRANSIENT_TRANSPORT = 'transient_transport'
MODEL_DELIVERY_UNKNOWN = 'model_delivery_unknown'
MODEL_CAPACITY_UNAVAILABLE = 'model_capacity_unavailable'
INVALID_MODEL_REPLY = 'invalid_model_reply'
INVALID_MODEL_REQUEST = 'invalid_model_request'
_PRE_SUBMISSION_UNAVAILABLE = 'model_unavailable_before_submission'


class TransientTransportError(RuntimeError):
    """A model call exhausted its transport retry budget."""


class ModelDeliveryUnknown(RuntimeError):
    """A submitted completion may have run without returning a usable response."""


class _BridgeCompletionError(RuntimeError):
    def __init__(self, code, request_id):
        self.code = code
        self.request_id = request_id if request_id and re.fullmatch(r'chatcmpl-[a-f0-9]{32}', request_id) else None
        detail = f' (bridge request {self.request_id})' if self.request_id else ''
        super().__init__(code + detail)


class ModelReplyRejected(_BridgeCompletionError):
    """The bridge permanently rejected the upstream reply."""

    def __init__(self, request_id):
        super().__init__(INVALID_MODEL_REPLY, request_id)


class ModelCapacityUnavailable(_BridgeCompletionError):
    """The submitted model turn ended with a capacity failure."""

    def __init__(self, request_id):
        super().__init__(MODEL_CAPACITY_UNAVAILABLE, request_id)


class ModelRefusal(RuntimeError):
    """The provider explicitly refused the completion."""


def model_request_invalid(exc):
    """Recognize a bad HTTP request through the SDK and openJiuwen wrappers."""
    while exc is not None:
        if isinstance(exc, (openai.APIStatusError, httpx.HTTPStatusError)):
            return exc.response.status_code == 400
        exc = exc.__cause__
    return False


def _unique_json_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Duplicate bridge response field')
    return fields


def _bridge_proves_pre_submission(response, request):
    """Recognize the configured bridge's pre-submission error on the wire."""
    request_ids = response.headers.get_list('x-request-id')
    if len(request_ids) != 1 or not re.fullmatch(r'chatcmpl-[a-f0-9]{32}', request_ids[0]):
        return False
    if response.headers.get_list('x-should-retry') not in ([], ['true']):
        return False
    content_types = response.headers.get_list('content-type')
    if len(content_types) != 1 or ',' in content_types[0]:
        return False
    if content_types[0].split(';', 1)[0].strip().lower() != 'application/json':
        return False
    client_ids = response.headers.get_list(CLIENT_REQUEST_HEADER)
    if client_ids and (len(client_ids) != 1 or not re.fullmatch(r'[a-f0-9]{32}', client_ids[0])
                       or client_ids != request.headers.get_list(CLIENT_REQUEST_HEADER)):
        return False
    try:
        body = response.json(object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError, httpx.ResponseNotRead):
        return False
    return body == {'error': {'message': _PRE_SUBMISSION_UNAVAILABLE, 'code': _PRE_SUBMISSION_UNAVAILABLE}}


def _transport_outcome(exc, *, allow_unverified_status_retries, require_pre_submission_proof):
    """Inspect structured failures and the causes carried by the SDK and openJiuwen."""
    outcome = None
    while exc is not None:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return TRANSIENT_TRANSPORT
        if isinstance(exc, (openai.APIStatusError, httpx.HTTPStatusError)):
            status = exc.response.status_code
            code = getattr(exc, 'code', None)
            if require_pre_submission_proof and (status == 429 or 500 <= status < 600
                                                 or code == _PRE_SUBMISSION_UNAVAILABLE):
                if (status == 503 and code in (None, _PRE_SUBMISSION_UNAVAILABLE)
                        and _bridge_proves_pre_submission(exc.response, exc.request)):
                    return TRANSIENT_TRANSPORT
                return MODEL_DELIVERY_UNKNOWN
            if status == 422 and code == INVALID_MODEL_REPLY:
                return ModelReplyRejected(exc.response.headers.get('x-request-id'))
            if status == 424 and code == MODEL_CAPACITY_UNAVAILABLE:
                return ModelCapacityUnavailable(exc.response.headers.get('x-request-id'))
            # The bridge can withhold a completed reply if its receipt write fails.
            if status == 424 and code in (MODEL_DELIVERY_UNKNOWN, 'bridge_provenance_unavailable'):
                return MODEL_DELIVERY_UNKNOWN
            retry_vetoed = exc.response.headers.get('x-should-retry') == 'false'
            if status == 503 and code == _PRE_SUBMISSION_UNAVAILABLE:
                return None if retry_vetoed else TRANSIENT_TRANSPORT
            if status in {429, 502, 503, 504} or (
                isinstance(exc, openai.InternalServerError) and 500 <= status < 600
            ):
                if not allow_unverified_status_retries:
                    return MODEL_DELIVERY_UNKNOWN
                return None if retry_vetoed else TRANSIENT_TRANSPORT
            return None
        # An HTTP transport failure outside the connection/pool cases above
        # can follow submission, even when its causal chain mentions a connection.
        if require_pre_submission_proof and isinstance(exc, httpx.RequestError):
            return MODEL_DELIVERY_UNKNOWN
        # A connection wrapper alone cannot distinguish a lost response from
        # a failure to connect. Look for a typed cause before deciding.
        if isinstance(exc, (TimeoutError, ConnectionResetError, httpx.TimeoutException, httpx.NetworkError,
                            httpx.RemoteProtocolError, openai.APIConnectionError)):
            outcome = MODEL_DELIVERY_UNKNOWN
        exc = exc.__cause__
    return outcome


async def retry_model_call(call, *, allow_unverified_status_retries=False, require_pre_submission_proof=False):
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

    progress = scheduler_progress.get()
    for attempt in range(retries + 1):
        if progress is not None:
            call_id = uuid.uuid4().hex
            progress.record('model_started', call_id)
        try:
            reply = await (call({CLIENT_REQUEST_HEADER: call_id}) if progress is not None else call())
        except Exception as exc:
            outcome = _transport_outcome(
                exc,
                allow_unverified_status_retries=False,
                require_pre_submission_proof=require_pre_submission_proof,
            )
            if progress is not None and outcome != MODEL_DELIVERY_UNKNOWN and (
                outcome == TRANSIENT_TRANSPORT or model_request_invalid(exc)
            ):
                progress.record('model_not_submitted', call_id)
            if allow_unverified_status_retries and not require_pre_submission_proof and outcome == MODEL_DELIVERY_UNKNOWN:
                outcome = _transport_outcome(
                    exc, allow_unverified_status_retries=True, require_pre_submission_proof=False,
                )
            if isinstance(outcome, _BridgeCompletionError):
                raise outcome from None
            if outcome == MODEL_DELIVERY_UNKNOWN:
                if require_pre_submission_proof:
                    raise ModelDeliveryUnknown('Scheduler model delivery could not be confirmed') from None
                raise ModelDeliveryUnknown(str(exc)) from exc
            if outcome != TRANSIENT_TRANSPORT:
                raise
            if attempt == retries:
                raise TransientTransportError(
                    f'Model bridge unavailable after {attempt + 1} call(s): {exc}') from exc
            await asyncio.sleep(delay)
            delay *= 2
        else:
            if progress is not None and (reply.content or reply.tool_calls or reply.finish_reason == 'content_filter'):
                progress.record('model_replied', call_id)
            return reply
