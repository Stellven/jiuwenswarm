"""Factory operator command for role configuration, bounded smoke and supervised launch."""
from __future__ import annotations

import argparse
from base64 import b64encode
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
import uuid

from . import agent_runtime
from .redact import sanitize
from .wave_worker_env import executor_override, without_cockpit_auth, worker_environment

SCHEMA = 'factory.operator-receipt/1'
TIMEOUT = 8
MAX_RESPONSE_BYTES = 32768
WORKER_ENVIRONMENTS = ('bluezone-worker', 'developer')
AGENT_ROLES = ('scheduler', 'actor', 'planner', 'cc-factory')
REVIEW_ROLES = ('checker', 'node-verifier')
ROLES = {
    'studio': ('access', *AGENT_ROLES, *REVIEW_ROLES),
    'cockpit': ('access', *AGENT_ROLES, *REVIEW_ROLES),
    'bluezone-worker': (*AGENT_ROLES, *REVIEW_ROLES),
    'developer': ('codex', *AGENT_ROLES, *REVIEW_ROLES),
}
TOOL_CONTRACT = {
    'scheduler': 'scoped_cc_tools',
    'actor': 'scoped_cc_tools',
    'checker': 'host_runs_checker_tools',
    'node-verifier': 'evidence_only',
    'planner': 'text_only',
    'cc-factory': 'text_only',
}
PROBE_TOOL = 'factory_operator_probe'


class ProbeError(Exception):
    """A client failure with a fixed diagnostic code."""


def _problem(receipt, code, detail):
    receipt['problems'].append({'code': code, 'detail': detail})


def _revision():
    root = Path(__file__).resolve().parents[2]
    if (root / '.git').exists():
        try:
            result = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                                    capture_output=True, text=True, timeout=2)
            revision = result.stdout.strip() if result.returncode == 0 else ''
        except (OSError, subprocess.TimeoutExpired):
            revision = ''
        source = 'checkout_head'
    else:
        revision = os.environ.get('FACTORY_BUILD_REVISION', '')
        source = 'build_metadata'
    if re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', revision):
        return {'sha': revision, 'source': source}
    return {'sha': None, 'source': 'unavailable'}


def _curl(url, *, body=None, bearer=None, basic=None, unix_socket=None):
    # curl's wall deadline covers DNS and connection setup. The config via stdin keeps
    # credentials out of process arguments. Disable user curl config and redirects.
    args = ['curl', '-q', '--silent', '--max-time', str(TIMEOUT),
            '--max-filesize', str(MAX_RESPONSE_BYTES), '--proto', '=https,http',
            '--write-out', '\n%{http_code}', '--config', '-']
    config = [f'url = {json.dumps(url)}']
    if unix_socket:
        args += ['--unix-socket', unix_socket, '--noproxy', '*']
    elif urlsplit(url).scheme == 'http' and agent_runtime.valid_model_endpoint(url):
        args += ['--noproxy', '*']
    if body is not None:
        config += ['header = "Content-Type: application/json"',
                   f'data-binary = {json.dumps(json.dumps(body))}']
    if bearer:
        config.append(f'header = {json.dumps("Authorization: Bearer " + bearer)}')
    if basic:
        config.append(f'header = {json.dumps("Authorization: Basic " + basic)}')
    try:
        result = subprocess.run(args, input='\n'.join(config) + '\n', capture_output=True,
                                encoding='utf-8', errors='replace', timeout=TIMEOUT + 2)
    except FileNotFoundError:
        raise ProbeError('curl_missing') from None
    except subprocess.TimeoutExpired:
        raise ProbeError('route_timeout') from None
    except OSError:
        raise ProbeError('route_unreachable') from None
    if result.returncode:
        raise ProbeError({5: 'route_unreachable', 6: 'route_unreachable', 7: 'route_unreachable',
                          28: 'route_timeout', 35: 'tls_failed', 60: 'tls_failed',
                          63: 'response_too_large'}.get(result.returncode, 'transport_failed'))
    data, _, code = result.stdout.rpartition('\n')
    if not re.fullmatch(r'[1-5][0-9]{2}', code):
        raise ProbeError('invalid_response')
    if code != '200':
        return int(code), {}
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise ProbeError('invalid_response') from None
    if not isinstance(payload, dict):
        raise ProbeError('invalid_response')
    return 200, payload


def _auth(receipt, env, name, required):
    receipt['auth'] = 'key_file' if env.get(f'{name}_FILE') else 'environment' if env.get(name) else 'none'
    try:
        key = agent_runtime.read_api_key(name, environ=env)
    except ValueError:
        _problem(receipt, 'auth_file_unavailable', f'Check that {name}_FILE is readable and nonempty.')
        return None
    if '\r' in key or '\n' in key or '\x00' in key or (receipt['auth'] != 'none' and not key.strip()):
        _problem(receipt, 'auth_invalid', f'Check the credential configured by {name} or {name}_FILE.')
    if required and receipt['auth'] == 'none':
        _problem(receipt, 'auth_missing', f'Set {name}_FILE or {name} for this route.')
    return key if receipt['auth'] != 'none' else None


def _public_model(model):
    if model and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model):
        return sanitize(model)
    return '<redacted>' if model else None


def _model_route(receipt, role, env, require_auth):
    reviewer = role in REVIEW_ROLES
    receipt.update(adapter='openjiuwen.deep_agent', model_tool_contract=TOOL_CONTRACT[role],
                   native_tool_call='not_run' if TOOL_CONTRACT[role] == 'scoped_cc_tools' else 'not_applicable')
    if reviewer and env.get('FACTORY_REVIEW_CMD'):
        receipt.update(adapter='factory.command_reviewer', model=None, auth='command_managed')
        if require_auth:
            _problem(receipt, 'command_auth_unverifiable', 'Check authentication with the configured reviewer command owner.')
        try:
            from .node_check import default_reviewer
            command = default_reviewer().argv
            if not command or not shutil.which(command[0]):
                _problem(receipt, 'review_command_unavailable', 'Check the FACTORY_REVIEW_CMD executable.')
        except (ImportError, OSError, ValueError):
            _problem(receipt, 'review_command_unavailable', 'Check reviewer dependencies and FACTORY_REVIEW_CMD.')
        return None, None, None

    if reviewer:
        endpoint_var, model_var = 'FACTORY_REVIEW_OPENAI_BASE_URL', 'FACTORY_REVIEW_MODEL'
        endpoint, model = env.get(endpoint_var, ''), env.get(model_var, '')
        key_name = 'FACTORY_REVIEW_API_KEY'
    else:
        runtime_role = 'actor' if role == 'cc-factory' else role
        endpoint_var, model_var = agent_runtime.BASE_URL, agent_runtime.MODEL[runtime_role]
        override = env.get('FACTORY_CC_FACTORY_MODEL') if role == 'cc-factory' else None
        if override:
            model_var = 'FACTORY_CC_FACTORY_MODEL'
        model = env.get(model_var, '').strip()
        endpoint = env.get(endpoint_var, '').strip()
        key_name = 'FACTORY_AGENT_API_KEY'

    if not agent_runtime.valid_model_endpoint(endpoint):
        code = 'model_endpoint_invalid' if endpoint else 'model_endpoint_missing'
        _problem(receipt, code, f'Set {endpoint_var} to an HTTPS or HTTP loopback model API.')
    if not model.strip():
        _problem(receipt, 'model_missing', f'Set {model_var} for this role.')
    key = _auth(receipt, env, key_name, require_auth)
    public_model = _public_model(model)
    if public_model and key and key in public_model:
        public_model = '<redacted>'
    receipt.update(model=public_model, model_setting=model_var)
    if not receipt['problems']:
        if reviewer:
            try:
                from .node_check import default_reviewer
                adapter = default_reviewer()
                endpoint, model = adapter.base_url, adapter.model
            except (ImportError, ValueError):
                _problem(receipt, 'review_adapter_unavailable', 'Check the Jiuwen reviewer runtime and timeout.')
        else:
            # Resolve using the same settings as the role rather than any subscription or review key.
            try:
                _, endpoint, model = agent_runtime.model_api_settings(runtime_role, override, environ=env)
            except ValueError:
                _problem(receipt, 'auth_file_unavailable', f'Check the configured {key_name}_FILE.')
        if importlib.util.find_spec('openjiuwen') is None:
            _problem(receipt, 'jiuwen_unavailable', 'Use the release Python with openJiuwen installed.')
    if endpoint and agent_runtime.valid_model_endpoint(endpoint):
        receipt['endpoint_fingerprint'] = hashlib.sha256(endpoint.rstrip('/').encode()).hexdigest()[:16]
    return endpoint, model, key


def _challenge():
    return uuid.uuid4().hex[:10]


def _tool_matches(calls, challenge):
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        return False
    call = calls[0]
    function = call.get('function')
    if not (call.get('type') == 'function' and isinstance(call.get('id'), str) and call['id']
            and isinstance(function, dict) and function.get('name') == PROBE_TOOL):
        return False
    try:
        return json.loads(function.get('arguments')) == {'challenge': challenge}
    except (TypeError, ValueError, RecursionError):
        return False


def _model_smoke(receipt, endpoint, model, key):
    receipt.update(verification='openai_wire', max_completion_tokens=64, deadline_seconds=TIMEOUT)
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
    payload['messages'] = [{'role': 'user', 'content': prompt}]
    try:
        status, data = _curl(endpoint.rstrip('/') + '/chat/completions', body=payload, bearer=key or 'not-required')
    except ProbeError as exc:
        _problem(receipt, str(exc), 'Check model endpoint reachability, Tailnet access and TLS.')
        return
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
    try:
        message = data['choices'][0]['message']
        if not isinstance(message, dict):
            raise TypeError
    except (KeyError, IndexError, TypeError):
        _problem(receipt, 'invalid_model_response', 'Expected a chat completions message.')
        return
    if expects_tool:
        receipt['native_tool_call'] = 'observed' if _tool_matches(message.get('tool_calls'), challenge) else 'missing'
        if receipt['native_tool_call'] == 'missing':
            _problem(receipt, 'native_tool_call_missing', 'The model must return the requested native tool call and challenge.')
    elif message.get('tool_calls') or str(message.get('content', '')).strip() != challenge:
        _problem(receipt, 'text_challenge_failed', 'Expected the text-only challenge response.')


def _access(receipt, args):
    studio = args.environment == 'studio'
    receipt.update(adapter='studio.factory_http' if studio else 'cockpit.tailnet_http',
                   verification='configuration', server_revision=None)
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
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in {'http', 'https'} and parsed.hostname and parsed.port != 0
                 and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment and not any(c.isspace() or ord(c) < 32 for c in url))
    except ValueError:
        valid = False
    if not valid:
        _problem(receipt, 'access_url_invalid', 'Use an HTTP(S) base URL without credentials, a query or a fragment.')
        return

    receipt['auth'] = 'unix_account' if unix_socket else 'anonymous'
    protected = args.require_auth and not studio
    basic = None
    if protected:
        if parsed.scheme != 'https' and not agent_runtime.valid_model_endpoint(url):
            _problem(receipt, 'cockpit_https_required', 'Use HTTPS for remote authenticated Cockpit access.')
            return
        key = _auth(receipt, os.environ, 'COCKPIT_OPERATOR_TOKEN', required=True)
        if receipt['problems']:
            return
        basic = b64encode(f'operator:{key}'.encode()).decode()
    path = '/api/factory/scheduler/environment' if studio else '/api/factory/cockpit/slots' if protected else '/healthz'
    if args.command == 'check':
        return
    receipt.update(verification='service_read', deadline_seconds=TIMEOUT * (2 if protected else 1))
    try:
        if protected:
            anonymous, _ = _curl(url.rstrip('/') + path)
            if anonymous != 401:
                _problem(receipt, 'cockpit_auth_boundary_unverified', 'Expected the protected Cockpit route to refuse an anonymous request with 401.')
                return
        status, data = _curl(url.rstrip('/') + path, basic=basic, unix_socket=unix_socket)
    except ProbeError as exc:
        code = str(exc)
        if code in {'route_timeout', 'route_unreachable'}:
            code = 'studio_unreachable' if studio else 'tailnet_or_cockpit_unreachable'
        hint = 'Check the configured Studio listener and local account access.' if studio else 'Check Tailnet reachability, ACLs and the Cockpit listener.'
        _problem(receipt, code, hint)
        return
    receipt['http_status'] = status
    if status in {401, 403}:
        _problem(receipt, 'access_auth_rejected', 'The listener requires an authorized service account or Cockpit credential.')
    elif status != 200:
        _problem(receipt, 'service_route_unavailable', 'Check the listener and the configured Factory route.')
    elif studio and isinstance(data.get('ready_for_live'), bool):
        receipt['scheduler_configured'] = data['ready_for_live'] and not data.get('custom_runner_injected', False)
    elif not studio and not protected and data.get('status') == 'ok' and isinstance(data.get('read_only'), bool):
        receipt['read_only'] = data['read_only']
    elif protected and isinstance(data.get('slots'), list):
        receipt['credential_protected_read'] = True
    else:
        _problem(receipt, 'unexpected_service_response', 'The response does not match the selected Factory route.')


def _codex_status(receipt, smoke):
    receipt.update(adapter='codex.cli', auth='unverified', model=None, model_tool_contract='outside_factory')
    codex = shutil.which('codex')
    if not codex:
        _problem(receipt, 'codex_unavailable', 'Install the Codex CLI in the current operator environment.')
    elif smoke:
        receipt.update(verification='local_cli_auth_status', deadline_seconds=TIMEOUT)
        try:
            status = subprocess.run([codex, 'login', 'status'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired):
            _problem(receipt, 'codex_status_unavailable', 'The Codex CLI could not check local login status.')
            return
        if status.returncode:
            _problem(receipt, 'codex_auth_missing_or_unavailable', 'Check Codex login under your own account.')
        else:
            receipt['auth'] = 'local_cli_authenticated'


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
    launch = commands.add_parser('launch', help='delegate to the existing Factory CLI in this worker environment')
    launch.add_argument('environment', choices=WORKER_ENVIRONMENTS)
    launch.add_argument('factory_args', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == 'launch':
        forwarded = args.factory_args
        if forwarded[:1] == ['--']:
            forwarded = forwarded[1:]
        os.execve(sys.executable, [sys.executable, '-m', 'jiuwenswarm.factory.cli', *forwarded],
                  without_cockpit_auth(os.environ))

    receipt = {'schema': SCHEMA, 'receipt_id': uuid.uuid4().hex, 'created_at': datetime.now(timezone.utc).isoformat(),
               'environment': args.environment, 'role': args.role, 'verification': 'configuration',
               'revision': _revision(), 'problems': []}
    if args.role not in ROLES[args.environment]:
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
            endpoint, model, key = _model_route(receipt, args.role, env, args.require_auth)
            if args.command == 'smoke' and not receipt['problems']:
                if endpoint is None:
                    _problem(receipt, 'model_smoke_unavailable', 'A command reviewer has no verifiable model wire route.')
                else:
                    _model_smoke(receipt, endpoint, model, key)
    receipt['status'] = 'unavailable' if receipt['problems'] else 'ok'
    print(json.dumps(receipt, sort_keys=True))
    return 69 if receipt['problems'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
