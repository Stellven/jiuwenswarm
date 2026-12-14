"""Resolve the same Factory role configuration for diagnostics and worker admission."""

import hashlib
import importlib.util
import os
import re

from . import agent_runtime
from .redact import sanitize, sensitive

AGENT_ROLES = ('scheduler', 'actor', 'planner', 'cc-factory', 'intent')
REVIEW_ROLES = ('checker', 'node-verifier')
CONTROLLER_ROLES = ('scheduler', 'actor', *REVIEW_ROLES)
WAVE_ROLES = (*CONTROLLER_ROLES, 'planner', 'intent')
LAUNCH_ENVIRONMENT = 'FACTORY_OPERATOR_LAUNCH_ENVIRONMENT'
TOOL_CONTRACT = {
    'scheduler': 'scoped_cc_tools',
    'actor': 'scoped_cc_tools',
    'checker': 'host_runs_checker_tools',
    'node-verifier': 'evidence_only',
    'planner': 'text_only',
    'cc-factory': 'text_only',
    'intent': 'text_only',
}
COCKPIT_TOKEN = 'COCKPIT_OPERATOR_TOKEN'


def problem(receipt, code, detail):
    receipt['problems'].append({'code': code, 'detail': detail})


def route_credential(receipt, env, name, required):
    source = agent_runtime.credential_source(name, env)
    receipt['auth'] = source
    if source == 'none' and required:
        problem(receipt, 'auth_missing', f'Set {name}_FILE or {name} for this route.')
        return None
    try:
        if name == COCKPIT_TOKEN:
            return agent_runtime.cockpit_operator_token(environ=env)
        return agent_runtime.read_api_key(name, environ=env, default=None)
    except ValueError as exc:
        problem(receipt, 'auth_file_unavailable' if source == 'key_file' else 'auth_invalid', str(exc))
        return None


def public_model(model):
    if model and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model):
        return model
    return '<redacted>' if model else None


def configured_credentials(env):
    secrets = set()
    for name, value in env.items():
        if name.endswith('_FILE'):
            credential = name[:-5]
            if value and (sensitive(credential, '') or credential.endswith('_TOKEN')):
                try:
                    secrets.add(agent_runtime.read_api_key(credential, environ=env))
                except ValueError:
                    continue
        elif value and (sensitive(name, value) or name.endswith('_TOKEN')):
            secrets.add(value)
    return secrets


def redact_receipt(receipt, env, *, route_keys=()):
    secrets = configured_credentials(env) | (set(route_keys) - {None, ''})
    extra = sorted(secrets, key=len, reverse=True)

    def redact(value):
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        return sanitize(value, extra_secrets=extra, encoding_errors='replace') if isinstance(value, str) else value

    return redact(receipt)


def model_route(receipt, role, env, require_auth=False):
    receipt.update(adapter='openjiuwen.deep_agent', transport='openai_completions',
                   model_tool_contract=TOOL_CONTRACT[role])
    if TOOL_CONTRACT[role] == 'scoped_cc_tools':
        receipt.update(wire_function_proposal='not_run', jiuwen_tool_execution='not_run')
    if role == 'intent':
        from . import ai_planner
        try:
            # Intent uses the Planner adapter when this resolver succeeds.
            ai_planner.default_model_invoke(environ=env)
        except ValueError:
            receipt.update(adapter='codex.subscription', transport='codex_subscription',
                           auth='subscription_unverified', model=None)
            if require_auth:
                problem(receipt, 'subscription_auth_unverified', 'Use Factory auth-status for the subscription account.')
            return None, None, None
        receipt['adapter'] = 'factory.intent_compiler'

    reviewer = role in REVIEW_ROLES
    if reviewer and env.get('FACTORY_REVIEW_CMD'):
        receipt.update(adapter='factory.command_reviewer', transport='command', model=None, auth='command_managed')
        if require_auth:
            problem(receipt, 'command_auth_unverifiable', 'Check authentication with the configured reviewer command owner.')
        try:
            from .node_check import default_reviewer
            if not default_reviewer(environ=env).executable(env):
                problem(receipt, 'review_command_unavailable',
                        'Use an absolute FACTORY_REVIEW_CMD executable or a name on an absolute PATH entry.')
        except (ImportError, OSError, ValueError):
            problem(receipt, 'review_command_unavailable', 'Check reviewer dependencies, timeout and FACTORY_REVIEW_CMD.')
        return None, None, None

    if reviewer:
        endpoint_var, model_var, key_name = (
            'FACTORY_REVIEW_OPENAI_BASE_URL', 'FACTORY_REVIEW_MODEL', 'FACTORY_REVIEW_API_KEY')
    else:
        runtime_role = {'cc-factory': 'actor', 'intent': 'planner'}.get(role, role)
        endpoint_var, model_var, key_name = (
            agent_runtime.BASE_URL, agent_runtime.MODEL[runtime_role], 'FACTORY_AGENT_API_KEY')
        if role == 'cc-factory' and env.get('FACTORY_CC_FACTORY_MODEL'):
            model_var = 'FACTORY_CC_FACTORY_MODEL'

    endpoint, model = env.get(endpoint_var, '').strip(), env.get(model_var, '').strip()
    if agent_runtime.valid_model_endpoint(endpoint):
        receipt['endpoint_fingerprint'] = hashlib.sha256(endpoint.rstrip('/').encode()).hexdigest()[:16]
    else:
        code = 'model_endpoint_invalid' if endpoint else 'model_endpoint_missing'
        problem(receipt, code, f'Set {endpoint_var} to an HTTPS or HTTP loopback model API.')
    if not model:
        problem(receipt, 'model_missing', f'Set {model_var} for this role.')
    key = route_credential(receipt, env, key_name, require_auth)
    receipt.update(model=public_model(model), model_setting=model_var)
    if model and any(secret in model for secret in configured_credentials(env)):
        problem(receipt, 'model_contains_credential', f'Set {model_var} to a model identifier.')
    if not receipt['problems']:
        if reviewer:
            try:
                from .node_check import default_reviewer
                adapter = default_reviewer(environ=env)
                endpoint, model = adapter.base_url, adapter.model
            except (ImportError, ValueError):
                problem(receipt, 'review_adapter_unavailable', 'Check the Jiuwen reviewer runtime and FACTORY_REVIEW_TIMEOUT.')
        else:
            try:
                resolved_key, endpoint, model = agent_runtime.model_api_settings(runtime_role, model, environ=env)
                if key is not None:
                    key = resolved_key
            except ValueError:
                problem(receipt, 'auth_file_unavailable', f'Check the configured {key_name}_FILE.')
        if importlib.util.find_spec('openjiuwen') is None:
            problem(receipt, 'jiuwen_unavailable', 'Use the release Python with openJiuwen installed.')
    return endpoint, model, key


def worker_preflight(roles, *, environ=None):
    env = os.environ if environ is None else environ
    results = []
    keys = []
    for role in roles:
        result = {'role': role, 'problems': []}
        _, _, key = model_route(result, role, env)
        results.append(result)
        keys.append(key)
    return redact_receipt(results, env, route_keys=keys)


def preflight_failures(results):
    return '; '.join(f"{result['role']} {item['code']} ({item['detail']})"
                     for result in results for item in result['problems'])
