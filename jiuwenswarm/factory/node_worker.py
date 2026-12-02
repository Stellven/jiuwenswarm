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
import shlex
import sys


AUTH_FILE = Path('subscription/codex-home/auth.json')


def worker_data(home, node_id=None):
    home = Path(home).resolve()
    return home / 'agent-data' if node_id is None else home / 'agent-data-nodes' / node_id


def worker_auth_problem(home, node_id=None):
    """Check the file this worker will read, including the run-owned login it can link."""
    shared = worker_data(home) / AUTH_FILE
    target = worker_data(home, node_id) / AUTH_FILE
    source = target if target.exists() or target.is_symlink() else shared
    if source.is_file():
        try:
            document = json.loads(source.read_bytes())
        except (ValueError, OSError):
            pass
        else:
            tokens = document.get('tokens') if isinstance(document, dict) else None
            if (isinstance(tokens, dict) and document.get('auth_mode') in (None, 'chatgpt')
                    and all(isinstance(tokens.get(key), str) and tokens[key].strip()
                            for key in ('id_token', 'access_token'))):
                return None
    profile = shlex.quote(str(source.parent))
    return ('The Factory worker has no readable ChatGPT sign-in. Sign in to its private profile before retrying: '
            f'(umask 077 && mkdir -p {profile} && '
            f'CODEX_HOME={profile} codex -c \'cli_auth_credentials_store="file"\' login)')


def worker_start_problem(home, work):
    for item in (*work.get('runnable', []), *work.get('to_finalize', [])):
        if problem := worker_auth_problem(home, item['node_id']):
            return problem
    return None


def _share_login(shared_data, node_data):
    """Link the operator login from the shared Factory profile to the isolated actor profile."""
    source = Path(shared_data).resolve() / AUTH_FILE
    target = Path(node_data).resolve() / AUTH_FILE
    if not source.is_file() or target.is_symlink() or target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(source)
    except FileExistsError:
        pass  # another turn already provisioned this profile


async def _run(request):
    home = Path(request['home']).resolve()
    node = request.get('node_id')
    # The Codex service caches the path on first access. Set it before importing the runtime.
    data = worker_data(home, node)
    os.environ['JIUWENSWARM_DATA_DIR'] = str(data)
    from .controller import Controller, configure_agent
    controller = Controller(home, grants=request.get('grants') or ())
    try:
        task = controller.store.get_task(request['task_id'])
        if problem := worker_auth_problem(home, node):
            from .run_pause import pause
            pause(controller.store, request['task_id'], problem, by='controller',
                  unworked=dict(node_id=node, turn=request['turn'], session=request['session_id'],
                                code='SIGN_IN_REQUIRED', detail=problem))
            return 'ACTOR_UNAVAILABLE'
        configure_agent(task, controller.grants, home, node_id=node, cwd=request.get('cwd'))
        if node is not None:
            _share_login(home / 'agent-data', data)
        try:
            return await controller._turn(request['task_id'], request['query'], request['turn'], request['session_id'], node_id=node)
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


def actor_catalog(roots, store_dir, grants, workspace, home, task_id, node_id=None, *, scheduler=False):
    """Serve actor materials and capabilities from the exact releases available to this session."""
    from jiuwenswarm.ccv2.agent_mcp import Catalog
    from jiuwenswarm.ccv2.ccv2 import CCError, Host
    from .cc_roles import release_kit
    from .final_binding import frozen_binding, require_binding_current
    from .scheduler_actions import require_running, selected_capsules
    from .store import Store
    from .taskgraph import plan_get

    with Store(home) as store:
        if not scheduler:
            require_running(store, task_id)
        graph = plan_get(store, task_id)
        pins = frozen_binding(store, task_id, node_id) if node_id else None
        if node_id:
            if pins is None:
                raise ValueError(f'Node {node_id} has no frozen scheduler dispatch')
            require_binding_current(store, task_id, node_id, pins)
        bound = {cc: pin['release'] for cc, pin in (pins or {}).get('releases', {}).items()}
        final = None
        selected = selected_capsules(store, task_id, node_id) if node_id else {}
        if node_id:
            from .final_binding import require_final
            final = require_final(store, task_id, node_id, purpose='actor profile')['final']
    control = {'factory.evidence', 'factory.node_check', 'factory.capsule_check', 'factory.node_verifier'}
    host = Host(store_dir)
    releases = dict(bound)
    for root in roots:
        for path in sorted(set(root.glob('*/cc.yaml')) | set(root.glob('*/components/*/cc.yaml'))):
            # Read the identity first. Unrelated capsules need not be installed for this actor.
            import yaml
            raw = yaml.safe_load(path.read_text(encoding='utf-8'))
            cc = raw['id']
            if cc not in releases and (scheduler or cc in control or not graph['nodes']):
                release = host.prepare(path.parent)
                releases[cc] = release
    kits = {}
    for cc, release in releases.items():
        kit = release_kit(*host.release(release), 'actor')
        pin = selected.get(cc)
        if pin and pin['release'] == release:
            kit['capabilities'] = [cap for cap in kit['capabilities'] if cap in pin['capabilities']]
        kits[release] = kit

    class ActorHost(Host):
        def describe(self, release):
            declared = super().describe(release)
            kit = kits[release]
            materials = kit['materials']
            caps = kit['capabilities']
            declared['capabilities'] = {k: v for k, v in declared['capabilities'].items() if k in caps}
            declared['materials'] = {k: v for k, v in declared['materials'].items() if k in materials}
            used = {c.get('using', 'default') for c in declared['capabilities'].values()}
            declared['bindings'] = {k: v for k, v in declared['bindings'].items() if k in used}
            return declared

        def material(self, release, name):
            if name not in kits[release]['materials']:
                raise CCError('UNKNOWN_MATERIAL', name)
            return super().material(release, name)

        def _admit(self, release, capability):
            if capability not in kits[release]['capabilities']:
                raise CCError('UNKNOWN_CAPABILITY', capability)
            if scheduler:
                return
            with Store(home) as store:
                require_running(store, task_id)
                if node_id:
                    require_binding_current(store, task_id, node_id, pins)
            if final and release in bound.values():
                # Native calls are also checked by their task API when they submit a job.
                from .scheduler import check_ceiling
                declaration, _ = self.release(release)
                changes = declaration['capabilities'][capability].get('changes', [])
                check_ceiling(final, declaration['id'], capability, effects=changes)

        def call(self, release, capability, inputs, **options):
            self._admit(release, capability)
            return super().call(release, capability, inputs, **options)

        def start(self, release, capability, inputs=None, **options):
            self._admit(release, capability)
            return super().start(release, capability, inputs, **options)

    class ActorCatalog(Catalog):
        dispatch_digest = pins['digest'] if pins else None

        def scan(self):
            from jiuwenswarm.ccv2.roles import read_audience_roles

            entries = []
            for cc, release in releases.items():
                declaration = self.host.describe(release)
                full_declaration, bundle = self.host.release(release)
                roles = read_audience_roles(full_declaration, bundle)
                entries.append(self.summary(declaration, release, Path(bundle).name, roles))
            return entries

        def release_for(self, cc):
            if cc not in releases:
                raise CCError('UNKNOWN_CC', cc)
            return releases[cc]

    catalog = ActorCatalog(roots, store_dir, grants, workspace)
    catalog.host = ActorHost(store_dir, resources=catalog.host.resources, session_grants=grants)
    return catalog


def mcp(argv):
    import argparse
    from jiuwenswarm.ccv2.agent_mcp import build

    parser = argparse.ArgumentParser()
    parser.add_argument('--ccs', action='append', type=Path, required=True)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--grant', action='append', default=[])
    args = parser.parse_args(argv)
    catalog = actor_catalog(args.ccs, args.store, args.grant, args.workspace, Path(os.environ['FACTORY_HOME']),
                            os.environ['FACTORY_TASK_ID'], os.environ.get('FACTORY_NODE_ID'),
                            scheduler=os.environ.get('FACTORY_AGENT_ROLE') == 'scheduler')
    # This MCP process serves a single profile. Its native subprocesses inherit the exact dispatch it admitted.
    if catalog.dispatch_digest:
        os.environ['FACTORY_ACTOR_DISPATCH_DIGEST'] = catalog.dispatch_digest
    else:
        os.environ.pop('FACTORY_ACTOR_DISPATCH_DIGEST', None)
    try:
        build(catalog).run()
    finally:
        catalog.stop_all()


if __name__ == '__main__':
    if sys.argv[1:2] == ['mcp']:
        mcp(sys.argv[2:])
    else:
        sys.exit(main())
