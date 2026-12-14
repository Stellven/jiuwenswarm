"""Factory operator command for role configuration, bounded smoke and supervised launch."""
from __future__ import annotations

import argparse
import asyncio
from base64 import b64encode
from contextlib import redirect_stdout
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from . import agent_runtime
from .operator_http import ACCESS_DEADLINE, MODEL_DEADLINE, ProbeError, request as _request
from .operator_preflight import (
    AGENT_ROLES, COCKPIT_TOKEN, LAUNCH_ENVIRONMENT, REVIEW_ROLES,
    model_route, problem as _problem, public_model, redact_receipt, route_credential,
)
from .operator_provenance import full_revision, source_revision
from .wave_worker_env import executor_override, without_cockpit_auth, worker_environment

SCHEMA = 'factory.operator-receipt/1'
WORKER_ENVIRONMENTS = ('bluezone-worker', 'developer')
ROLES = {
    'studio': ('access', *AGENT_ROLES, *REVIEW_ROLES),
    'cockpit': ('access', *AGENT_ROLES, *REVIEW_ROLES),
    'bluezone-worker': (*AGENT_ROLES, *REVIEW_ROLES),
    'developer': ('codex', *AGENT_ROLES, *REVIEW_ROLES),
}
PROBE_TOOL = 'factory_operator_probe'


def _challenge():
    return uuid.uuid4().hex[:10]


def _tool_matches(calls, challenge):
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        return False
    call = calls[0]
    function = call.get('function')
    if not (call.get('type') == 'function' and isinstance(call.get('id'), str) and call['id']
            and len(call['id']) <= 256 and call['id'].isascii() and call['id'].isprintable()
            and isinstance(function, dict) and function.get('name') == PROBE_TOOL):
        return False
    try:
        return json.loads(function.get('arguments')) == {'challenge': challenge}
    except (TypeError, ValueError, RecursionError):
        return False


def _observe_revision(receipt, response, prefix, expected):
    receipt[f'{prefix}_revision'] = response.revision
    receipt[f'{prefix}_revision_source'] = response.revision_source or 'unavailable'
    receipt[f'{prefix}_revision_status'] = 'reported' if response.revision else 'unavailable'
    if expected:
        observed = response.revision
        if observed != expected:
            _problem(receipt, 'revision_mismatch' if observed else 'revision_unavailable',
                     'The responding service must report the expected full release SHA.')
            return False
        if response.revision_source not in {'build_metadata', 'checkout_head/clean'}:
            _problem(receipt, 'revision_tree_unverified', 'The responding checkout must report a clean source tree.')
            return False
        receipt[f'{prefix}_revision_status'] = 'matched'
    return True


def _model_smoke(receipt, endpoint, model, key, args):
    receipt.update(verification='openai_wire', requested_max_completion_tokens=64,
                   completion_token_limit_enforcement='unverified', deadline_seconds=MODEL_DEADLINE,
                   bridge_revision=None, bridge_revision_status='unavailable')
    challenge = _challenge()
    expects_tool = receipt['model_tool_contract'] == 'scoped_cc_tools'
    payload = {'model': model, 'max_tokens': 64, 'stream': False}
    prompt = f'Return exactly {challenge}.'
    if expects_tool:
        prompt = f'Call {PROBE_TOOL} once with challenge equal to {challenge}.'
        payload['tools'] = [{'type': 'function', 'function': {
            'name': PROBE_TOOL, 'description': 'Echo a fixed smoke challenge. No external effects.',
            'parameters': {'type': 'object', 'properties': {'challenge': {'type': 'string'}},
                           'required': ['challenge'], 'additionalProperties': False},
        }}]
        payload['tool_choice'] = {'type': 'function', 'function': {'name': PROBE_TOOL}}
    payload['messages'] = [{'role': 'user', 'content': prompt}]
    try:
        response = _request(endpoint.rstrip('/') + '/chat/completions', body=payload,
                            bearer=key or 'not-required', deadline=MODEL_DEADLINE)
    except ProbeError as exc:
        _problem(receipt, str(exc), 'Check model endpoint reachability, Tailnet access and TLS.')
        return
    status, data = response.status, response.body
    receipt['http_status'] = status
    if status != 200:
        code, hint = {
            400: ('model_request_unsupported', 'Check the selected model and its completions request support.'),
            401: ('model_auth_rejected', 'Check the selected role credential.'),
            403: ('model_auth_rejected', 'Check the selected role credential and provider access.'),
            404: ('model_or_route_unavailable', 'Check the model identifier and completions base URL.'),
            429: ('model_rate_limited', 'Check service quota for the selected model.'),
        }.get(status, ('model_request_failed', 'Check model availability and request support for this route.'))
        _problem(receipt, code, hint)
        return
    if not _observe_revision(receipt, response, 'bridge', args.expect_revision):
        return
    returned_model = data.get('model')
    if not isinstance(returned_model, str) or not returned_model:
        _problem(receipt, 'response_model_missing', 'The completions response must report the model.')
        return
    receipt['response_model'] = public_model(returned_model)
    if returned_model not in (model, args.response_model_alias):
        _problem(receipt, 'response_model_mismatch', 'The reported model differs from the requested model and its explicit alias.')
        return
    receipt['response_model_match'] = 'exact' if returned_model == model else 'explicit_alias'
    try:
        message = data['choices'][0]['message']
        if not isinstance(message, dict):
            raise TypeError
    except (KeyError, IndexError, TypeError):
        _problem(receipt, 'invalid_model_response', 'Expected a chat completions message.')
        return
    if expects_tool:
        calls = message.get('tool_calls')
        if not _tool_matches(calls, challenge):
            receipt['wire_function_proposal'] = 'missing'
            _problem(receipt, 'function_proposal_missing', 'Expected the named function proposal with the matching challenge.')
            return
        receipt['wire_function_proposal'] = 'observed'
        if args.require_tool_execution:
            _verify_jiuwen_echo(receipt, calls[0], challenge)
    elif message.get('tool_calls') or str(message.get('content', '')).strip() != challenge:
        _problem(receipt, 'text_challenge_failed', 'Expected the text-only challenge response.')


def _verify_jiuwen_echo(receipt, call, challenge):
    from .operator_echo import ECHO_DEADLINE, execute_proposal

    receipt['tool_execution_deadline_seconds'] = ECHO_DEADLINE
    try:
        evidence = asyncio.run(execute_proposal(receipt['role'], call, challenge, receipt['receipt_id']))
    except Exception:
        evidence = None
    if evidence is None:
        receipt['jiuwen_tool_execution'] = 'unverified'
        _problem(receipt, 'jiuwen_tool_execution_unverified', 'The local DeepAgent echo needs a matching tool result.')
        return
    receipt.update(verification='openai_wire_and_jiuwen_echo', jiuwen_tool_execution='observed',
                   jiuwen_tool_receipt={'method': 'verified_proposal_replay', **evidence})


def _access(receipt, args):
    studio = args.environment == 'studio'
    service = 'studio.scheduler' if studio else 'cockpit.tailnet'
    receipt.update(adapter='studio.factory_http' if studio else 'cockpit.tailnet_http',
                   verification='configuration', server_revision=None,
                   server_revision_status='unavailable', server_identity='unavailable')
    url = args.url or (None if studio else os.environ.get('FACTORY_COCKPIT_URL'))
    unix_socket = None
    if studio and not url:
        from jiuwenswarm.production_studio_client import settings
        try:
            config = settings()
            if config and Path(config['socket']).is_socket():
                unix_socket = config['socket']
        except (OSError, ValueError, TypeError, AttributeError):
            config = None
        if not unix_socket:
            _problem(receipt, 'studio_socket_unavailable', 'Check managed Studio policy and socket access as the service account.')
            return
        url = 'http://localhost'
    if not url:
        _problem(receipt, 'cockpit_url_missing', 'Set FACTORY_COCKPIT_URL or pass --url for the Tailnet listener.')
        return
    parsed = agent_runtime.http_destination(url)
    if parsed is None:
        _problem(receipt, 'access_url_invalid', 'Use one HTTP(S) base URL without credentials, a query or a fragment.')
        return

    receipt['auth'] = 'unix_account' if unix_socket else 'anonymous'
    protected = args.require_auth and not studio
    basic = None
    if protected:
        if parsed.scheme != 'https' and not agent_runtime.valid_model_endpoint(url):
            _problem(receipt, 'cockpit_https_required', 'Use HTTPS for remote authenticated Cockpit access.')
            return
        key = route_credential(receipt, os.environ, COCKPIT_TOKEN, required=True)
        if receipt['problems']:
            return
        basic = b64encode(f'operator:{key}'.encode()).decode()
    path = '/api/factory/scheduler/environment' if studio else '/api/factory/cockpit/slots' if protected else '/healthz'
    if args.command == 'check':
        return
    receipt.update(verification='service_read', deadline_seconds=ACCESS_DEADLINE * (2 if protected else 1))
    try:
        if protected:
            anonymous = _request(url.rstrip('/') + path)
            if anonymous.status != 401:
                _problem(receipt, 'cockpit_auth_boundary_unverified', 'Expected the protected Cockpit route to refuse an anonymous request with 401.')
                return
            if not _observe_access_service(receipt, anonymous, service, args.expect_revision):
                return
        response = _request(url.rstrip('/') + path, basic=basic, unix_socket=unix_socket)
    except ProbeError as exc:
        code = str(exc)
        if code in {'route_timeout', 'route_unreachable'}:
            code = 'studio_unreachable' if studio else 'tailnet_or_cockpit_unreachable'
        hint = 'Check the configured Studio listener and local account access.' if studio else 'Check Tailnet reachability, ACLs and the Cockpit listener.'
        if code == 'tls_trust_configuration_invalid':
            hint = 'Check that SSL_CERT_FILE points to a readable PEM CA bundle.'
        elif code in {'tls_certificate_verification_failed', 'tls_failed'}:
            hint = 'Check the listener TLS certificate, URL hostname and trusted CA bundle.'
        _problem(receipt, code, hint)
        return
    status, data = response.status, response.body
    receipt['http_status'] = status
    if studio and status == 200:
        receipt['verification'] = 'reachability'
    if protected and (response.revision, response.revision_source, response.service) != (
        anonymous.revision, anonymous.revision_source, anonymous.service
    ):
        _problem(receipt, 'cockpit_revision_changed', 'The protected and anonymous replies must identify the same listener.')
        return
    if status in {401, 403}:
        _problem(receipt, 'access_auth_rejected', 'The listener requires an authorized service account or Cockpit credential.')
    elif status != 200:
        _problem(receipt, 'service_route_unavailable', 'Check the listener and the configured Factory route.')
    elif not _observe_access_service(receipt, response, service, args.expect_revision):
        return
    elif studio:
        if response.service is None:
            return
        live_ready, custom_runner = data.get('ready_for_live'), data.get('custom_runner_injected')
        if isinstance(live_ready, bool) and isinstance(custom_runner, bool):
            receipt.update(verification='service_read', scheduler_configured=live_ready and not custom_runner)
        else:
            _problem(receipt, 'unexpected_service_response', 'The response does not match the Studio scheduler environment.')
    elif not studio and not protected and data.get('status') == 'ok' and isinstance(data.get('read_only'), bool):
        receipt['read_only'] = data['read_only']
    elif protected and isinstance(data.get('slots'), list):
        receipt['credential_protected_read'] = True
    else:
        _problem(receipt, 'unexpected_service_response', 'The response does not match the selected Factory route.')


def _observe_access_service(receipt, response, service, expected):
    receipt['server_identity'] = response.service or 'unavailable'
    if not _observe_revision(receipt, response, 'server', expected):
        return False
    if response.service != service and (response.service or expected):
        _problem(receipt, 'service_identity_unverified', 'The response must identify the selected Factory service.')
        return False
    return True


def _codex_command(codex, *arguments):
    return subprocess.run([codex, *arguments], capture_output=True, text=True, errors='replace',
                          timeout=ACCESS_DEADLINE, check=False)


def _codex_status(receipt, smoke):
    receipt.update(adapter='codex.cli', auth='unverified', credential_mode='unverified',
                   model=None, model_tool_contract='outside_factory')
    codex = shutil.which('codex')
    if not codex:
        _problem(receipt, 'codex_unavailable', 'Install the Codex CLI in the current operator environment.')
    elif smoke:
        receipt.update(verification='local_cli_auth_status', deadline_seconds=2 * ACCESS_DEADLINE)
        try:
            version = _codex_command(codex, '--version')
            if version.returncode == 0:
                match = re.fullmatch(r'codex(?:-cli)? ([0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+-]*)', version.stdout.strip())
                if match:
                    receipt['codex_version'] = match[1]
            status = _codex_command(codex, 'login', 'status')
        except (OSError, subprocess.TimeoutExpired):
            _problem(receipt, 'codex_status_unavailable', 'The Codex CLI could not check local login status.')
            return
        if status.returncode:
            _problem(receipt, 'codex_auth_missing_or_unavailable', 'Check Codex login under your own account.')
            return
        lines = {line.strip().lower() for line in (status.stdout + '\n' + status.stderr).splitlines()}
        subscription = 'logged in using chatgpt' in lines
        api_key = any(line.startswith(('api key configured', 'logged in using an api key')) for line in lines)
        if subscription and not api_key:
            receipt.update(credential_mode='chatgpt_subscription', auth='local_subscription_sign_in')
        else:
            receipt['credential_mode'] = 'api_key' if api_key and not subscription else 'unknown'
            _problem(receipt, 'codex_subscription_unverified', 'Use a verified ChatGPT sign-in for personal subscription evidence.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=SCHEMA)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('check', 'smoke'):
        command = commands.add_parser(name)
        command.add_argument('environment', choices=ROLES)
        command.add_argument('role', choices=sorted({role for roles in ROLES.values() for role in roles}))
        command.add_argument('--url', help='Studio or Cockpit base URL for the access role')
        command.add_argument('--require-auth', action='store_true', help='Require a model key or use the protected Cockpit route')
        if name == 'smoke':
            command.add_argument('--expect-revision', help='Require the responding service to report this full source SHA')
            command.add_argument('--response-model-alias', help='Explicit alternate model identifier accepted from the provider')
            command.add_argument('--require-tool-execution', action='store_true',
                                 help='Require a correlated Jiuwen echo for an actor or scheduler proposal')
    launch = commands.add_parser('launch', help='delegate to the existing Factory CLI in this worker environment')
    launch.add_argument('environment', choices=WORKER_ENVIRONMENTS)
    launch.add_argument('factory_args', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == 'launch':
        forwarded = args.factory_args
        if forwarded[:1] == ['--']:
            forwarded = forwarded[1:]
        env = without_cockpit_auth(os.environ)
        env[LAUNCH_ENVIRONMENT] = args.environment
        os.execve(sys.executable, [sys.executable, '-m', 'jiuwenswarm.factory.cli', *forwarded], env)

    # Jiuwen and adapter imports may initialize console logging on stdout.
    with redirect_stdout(sys.stderr):
        receipt, key = _check(args)
    print(json.dumps(redact_receipt(receipt, os.environ, route_keys=(key,)), sort_keys=True))
    return 69 if receipt['problems'] else 0


def _check(args):
    receipt = {'schema': SCHEMA, 'receipt_id': uuid.uuid4().hex, 'created_at': datetime.now(timezone.utc).isoformat(),
               'environment': args.environment, 'role': args.role, 'verification': 'configuration',
               'revision': source_revision(), 'problems': []}
    key = None
    if args.command == 'smoke' and args.expect_revision and (
        not full_revision(args.expect_revision) or args.role == 'codex'
    ):
        _problem(receipt, 'expected_revision_invalid', 'Supply a full source SHA for an HTTP service or model route.')
    elif args.command == 'smoke' and args.require_tool_execution and args.role not in {'actor', 'scheduler'}:
        _problem(receipt, 'tool_execution_option_unavailable', 'Use this option for the scheduler or actor.')
    elif args.command == 'smoke' and args.response_model_alias and args.role in {'access', 'codex'}:
        _problem(receipt, 'model_alias_option_unavailable', 'Supply a model alias for a model route.')
    elif args.role not in ROLES[args.environment]:
        _problem(receipt, 'role_unavailable', 'Select a role implemented in this environment.')
    elif args.url and args.role != 'access':
        _problem(receipt, 'url_requires_access_role', 'Configure model endpoints through their role environment variables.')
    elif args.require_auth and (args.role == 'codex' or (args.environment, args.role) == ('studio', 'access')):
        _problem(receipt, 'auth_option_unavailable', 'Use this option for a model route or protected Cockpit access.')
    elif args.role == 'access':
        _access(receipt, args)
    elif args.role == 'codex':
        _codex_status(receipt, args.command == 'smoke')
    else:
        env = os.environ
        if args.environment == 'cockpit':
            override = executor_override(env)
            if override != '':
                _problem(receipt, 'cockpit_worker_unavailable', 'The built-in wave executor is disabled or overridden.')
            env = worker_environment(env)
        if not receipt['problems']:
            endpoint, model, key = model_route(receipt, args.role, env, args.require_auth)
            if args.command == 'smoke' and not receipt['problems']:
                if endpoint is None:
                    _problem(receipt, 'model_smoke_unavailable',
                             'This transport has no HTTP model smoke. Check the command or Factory subscription separately.')
                else:
                    _model_smoke(receipt, endpoint, model, key, args)
    receipt['status'] = 'unavailable' if receipt['problems'] else 'ok'
    return receipt, key


if __name__ == '__main__':
    raise SystemExit(main())
