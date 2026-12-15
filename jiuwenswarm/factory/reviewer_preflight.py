"""Shared, network-free validation for paid Factory reviewer admission."""

import math
import os

from .agent_runtime import read_api_key, valid_model_endpoint


class ReviewerPreflightError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.detail = {'code': code, 'message': message}


def preflight(environ=None):
    env = os.environ if environ is None else environ
    if not env.get('FACTORY_REVIEW_MODEL', '').strip():
        raise ReviewerPreflightError('reviewer_model_missing', 'Set FACTORY_REVIEW_MODEL (gpt-6.2-sol on Bluezone) for the shared Factory reviewer.')
    if env.get('FACTORY_REVIEW_CMD'):
        raise ReviewerPreflightError('reviewer_command_conflict', 'Unset FACTORY_REVIEW_CMD to use the shared Factory reviewer.')
    if not valid_model_endpoint(env.get('FACTORY_REVIEW_OPENAI_BASE_URL', '').strip()):
        raise ReviewerPreflightError('reviewer_endpoint_invalid',
                                     'Set FACTORY_REVIEW_OPENAI_BASE_URL to an HTTPS or HTTP loopback endpoint.')
    try:
        timeout = float(env.get('FACTORY_REVIEW_TIMEOUT', '600'))
    except ValueError:
        timeout = 0
    if not math.isfinite(timeout) or timeout <= 0:
        raise ReviewerPreflightError('reviewer_timeout_invalid', 'Set FACTORY_REVIEW_TIMEOUT to a positive finite value.')

    try:
        read_api_key('FACTORY_REVIEW_API_KEY', environ=env)
    except ValueError as exc:
        raise ReviewerPreflightError('reviewer_key_unavailable', str(exc)) from None
