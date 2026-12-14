"""Effective environment of a managed Cockpit wave subprocess."""

ACTOR_MODEL = 'gpt-6.2-sol'
BUILTIN_EXECUTOR = {'', 'auto', 'builtin', '1', 'true'}


def executor_override(env):
    """Return the custom command, an empty string for built-in, or None for disabled."""
    configured = env.get('FACTORY_CONTINUOUS_RUN_EXECUTOR', '').strip()
    if env.get('FACTORY_CONTINUOUS_RUN_MOCK', '').lower() in {'1', 'true', 'yes'}:
        return None
    if configured.lower() in {'off', 'mock', '0'}:
        return None
    return '' if configured.lower() in BUILTIN_EXECUTOR else configured


def without_cockpit_auth(parent):
    env = dict(parent)
    env.pop('COCKPIT_OPERATOR_TOKEN', None)
    env.pop('COCKPIT_OPERATOR_TOKEN_FILE', None)
    return env


def worker_environment(parent):
    env = without_cockpit_auth(parent)
    env.update(FACTORY_ACTOR_MODEL=ACTOR_MODEL, PYTHONDONTWRITEBYTECODE='1')
    env.setdefault('FACTORY_PLANNER_MODEL', ACTOR_MODEL)
    env.setdefault('FACTORY_SCHEDULER_MODEL', ACTOR_MODEL)
    return env
