"""One node-bound worker turn in its own process (parallel execution, parallel_run.py).

The Codex transport reads one MCP configuration per process, so a node's binding (FACTORY_NODE_ID) and its
checkout must live in a process of their own: this module configures the node's profile (controller.configure_agent
with node_id), shares the operator's Codex login with it, runs one turn and prints ``{"error": <code or null>}``.
Input: one JSON object on stdin (home, task_id, node_id or null, query, turn, session_id, grants, cwd).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys


def _share_login(shared_data, node_data):
    """Link the operator's Codex credentials into the node's profile (never copied)."""
    from jiuwenswarm.common.utils import get_user_workspace_dir
    saved = os.environ.get('JIUWENSWARM_DATA_DIR')
    try:
        os.environ['JIUWENSWARM_DATA_DIR'] = str(shared_data)
        source = Path(get_user_workspace_dir()).resolve() / 'subscription' / 'codex-home' / 'auth.json'
        os.environ['JIUWENSWARM_DATA_DIR'] = str(node_data)
        target = Path(get_user_workspace_dir()).resolve() / 'subscription' / 'codex-home' / 'auth.json'
    finally:
        if saved is None:
            os.environ.pop('JIUWENSWARM_DATA_DIR', None)
        else:
            os.environ['JIUWENSWARM_DATA_DIR'] = saved
    if source.exists() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)


async def _run(request):
    from .controller import Controller, configure_agent
    home = Path(request['home'])
    controller = Controller(home, grants=request.get('grants') or ())
    try:
        task = controller.store.get_task(request['task_id'])
        node = request.get('node_id')
        configure_agent(task, controller.grants, home, node_id=node, cwd=request.get('cwd'))
        if node is not None:
            _share_login(home / 'agent-data', home / 'agent-data-nodes' / node)
        try:
            return await controller._turn(request['task_id'], request['query'], request['turn'], request['session_id'])
        finally:
            from jiuwenswarm.server.runtime.codex_subscription.service import get_service
            await get_service().transport.close()
    finally:
        controller.store.close()


def main():
    request = json.load(sys.stdin)
    try:
        error = asyncio.run(_run(request))
    except Exception as exc:  # noqa: BLE001 - reported to the supervisor as a session error
        print(json.dumps(dict(error='NEW_SESSION_REQUIRED', detail=str(exc)[:300])))
        return 1
    print(json.dumps(dict(error=error)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
