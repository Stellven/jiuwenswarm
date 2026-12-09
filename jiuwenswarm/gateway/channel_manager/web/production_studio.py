"""PC deployment policy for the Factory Studio server and its campaign clients."""
import os
from pathlib import Path

from jiuwenswarm.production_studio_client import settings


def active_version(config):
    from jiuwenswarm.factory import planner_versions
    root = Path(config['registry']).resolve()
    if planner_versions.registry() != root:
        raise ValueError('Production Studio is not using its configured RSI planner registry')
    _, version = planner_versions.head(root)
    planner_versions.source_for(root, version)
    return version


def _in_service():
    return any(line.split(':', 2)[-1].endswith('/factory-production-studio.service')
               for line in Path('/proc/self/cgroup').read_text().splitlines())


def require_production_service(config=None):
    """Also usable by a legacy ASGI launcher before it loads its older checkout."""
    config = settings() if config is None else config
    if config is not None and not _in_service():
        raise RuntimeError(f"Use the production Studio at {config['socket']} to submit campaigns")


def attach(app):
    config = settings()
    if config is None or hasattr(app.state, 'production_studio_lock'):
        return
    import fcntl
    message = f"Use the production Studio at {config['socket']} to submit campaigns"
    # A manual launcher must not become production when the service is offline.
    require_production_service(config)
    lock_dir = Path(os.environ['XDG_RUNTIME_DIR']) / 'factory-production-studio'
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    handle = (lock_dir / 'server.lock').open('a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active_version(config)
    except BlockingIOError as exc:
        handle.close()
        raise RuntimeError(message) from exc
    except Exception:
        handle.close()
        raise
    app.state.production_studio_lock = handle
