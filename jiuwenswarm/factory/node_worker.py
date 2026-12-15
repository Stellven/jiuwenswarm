"""Run one Factory actor turn with its task- or node-bound tool profile.

Read one JSON request from stdin and print ``{"error": <code or null>}``.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys


def worker_start_problem(_home, work):
    from .agent_runtime import runtime_problems
    if work.get('runnable') or work.get('to_finalize'):
        return '; '.join(runtime_problems('actor')) or None
    return None


def _actor_cwd(store, task, grants, node_id, cwd):
    """Let a serial read-only delivery reach the inputs beside its owned source checkout."""
    from .final_binding import require_final

    workspace = store.home / 'agent-workspace'
    source = (task.get('source') or {}).get('subpath')
    if (not node_id or cwd is None or not source
            or 'workspace.read' not in grants or 'workspace.read' not in task.get('allowed_effects', ())):
        return cwd
    assigned = Path(cwd).resolve()
    if (assigned != workspace / source or not assigned.is_relative_to(workspace)
            or not assigned.is_dir()):
        return cwd
    try:
        final = require_final(store, task['task_id'], node_id, purpose='actor workspace')['final'] or {}
    except ValueError:
        return cwd  # This turn still uses its assigned checkout when there is no admitted final.
    ceiling = final.get('authority_ceiling') or {}
    if (final.get('kind') == 'deliver' and ceiling.get('workspace') == 'read'
            and 'workspace.read' in ceiling.get('effects', ('workspace.read',))):
        return workspace
    return cwd


async def _run(request):
    home = Path(request['home']).resolve()
    node = request.get('node_id')
    from .agent_runtime import runtime_problems
    from .controller import Controller, configure_agent
    from .store import ScopeDenied
    controller = Controller(home, grants=request.get('grants') or ())
    try:
        task = controller.store.get_task(request['task_id'])
        problem = '; '.join(runtime_problems('actor'))
        code = 'MODEL_API_UNAVAILABLE'
        cwd = request.get('cwd')
        if not problem:
            try:
                grants = controller.grants
                assigned = _actor_cwd(controller.store, task, grants, node, cwd)
                if assigned != cwd:
                    grants = set(grants) - {'workspace.write'}
                cwd = assigned
                mcp = configure_agent(task, grants, home, node_id=node, cwd=cwd)
            except ScopeDenied as exc:
                problem, code = str(exc), 'WORKSPACE_UNAVAILABLE'
        if problem:
            from .run_pause import pause
            pause(controller.store, request['task_id'], problem, by='controller',
                  unworked=dict(node_id=node, turn=request['turn'], session=request['session_id'], code=code, detail=problem))
            return 'ACTOR_UNAVAILABLE'
        query = request['query']
        if node is not None:
            from .parallel_run import ACTOR_INSTRUCTIONS
            message = json.loads(query)
            workspace = Path(cwd) if cwd is not None else home / 'agent-workspace'
            message.update(objective=task['objective'], operator_labels=task.get('operator_labels', {}),
                           resources=task.get('resources', {}), workspace=str(workspace.resolve()),
                           instructions=ACTOR_INSTRUCTIONS)
            query = json.dumps(message, ensure_ascii=False)
        return await controller._turn(request['task_id'], query, request['turn'], request['session_id'],
                                      node_id=node, mcp_path=mcp)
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
    from jiuwenswarm.ccv2.ccv2 import CCError, Host, port
    from .cc_roles import release_kit
    from .cc_selection import require_selected_runner
    from .final_binding import frozen_binding, require_binding_current
    from .profile_gaps import task_releases
    from .scheduler import extra_capsules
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
        source_release = bound.get('factory.source_workbench')
        final = None
        selected = selected_capsules(store, task_id, node_id, bound_releases=bound) if node_id else {}
        for pin in selected.values():
            registration = store.read(task_id, pin['registration'])['values']
            require_selected_runner(store.home / 'ccstore', pin, registration)
        selected = task_releases(store, task_id) | selected
        extras = extra_capsules(store, pins) if pins and not scheduler else {}
        bound.update({cc: pin['release'] for cc, pin in extras.items()})
        if node_id:
            from .final_binding import require_final
            final = require_final(store, task_id, node_id, purpose='actor profile')['final']
    from .node_contract import node_review
    deterministic_only = bool(final and 'ccs' in final and not node_review(final))
    control = ({'factory.evidence', 'factory.node_check', 'factory.node_verifier'}
               if deterministic_only else
               {'factory.evidence', 'factory.node_check', 'factory.capsule_check', 'factory.node_verifier'})
    host = Host(store_dir)
    releases = dict(bound)
    extra_releases = {pin['release'] for pin in extras.values()}
    for root in roots:
        for path in sorted(set(root.glob('*/cc.yaml')) | set(root.glob('*/components/*/cc.yaml'))):
            # Read the identity first. Unrelated capsules need not be installed for this actor.
            import yaml
            raw = yaml.safe_load(path.read_text(encoding='utf-8'))
            cc = raw['id']
            if cc not in releases and (scheduler or cc in control or not graph['nodes']):
                release = host.prepare(path.parent)
                releases[cc] = release
    kits, artifact_ports = {}, {}
    for cc, release in releases.items():
        declaration, bundle = host.release(release)
        kit = release_kit(declaration, bundle, 'actor')
        pin = extras.get(cc) or selected.get(cc)
        if pin and pin['release'] == release:
            kit['capabilities'] = [cap for cap in kit['capabilities'] if cap in pin['capabilities']]
        kits[release] = kit
        artifact_ports[release] = {
            name: [key for key, spec in declaration['capabilities'][name]['takes'].items()
                   if port(spec, declaration['defs'])['kind'] == 'artifact']
            for name in kit['capabilities']
        }

    class ActorHost(Host):
        def consumer_scope(self, release):
            if node_id and not scheduler:
                for cc, pin in selected.items():
                    if pin['release'] == release and pin.get('registration') and bound.get(cc) == release:
                        return dict(task_id=task_id, node_id=node_id, cc=cc, binding=pins['digest'],
                                    registration=pin['registration'])
                if source_release == release:
                    return dict(task_id=task_id, node_id=node_id, cc='factory.source_workbench', binding=pins['digest'])
            return None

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

        def _require_registered_artifact(self, ref):
            digest = ref.get('sha256') if isinstance(ref, dict) else None
            if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
                raise CCError('INVALID_INPUT', 'A content-addressed Factory artifact is required')
            artifact = self.store / 'artifacts' / digest
            if (ref.get('uri') != artifact.as_uri() or artifact.is_symlink()
                    or artifact.parent.resolve() != artifact.parent):
                raise CCError('ARTIFACT_NOT_REGISTERED', 'Use cc_artifact or an artifact returned by a Factory CC')

        def artifact_path(self, ref):
            self._require_registered_artifact(ref)
            return super().artifact_path(ref)

        def native_environment(self, cc_id, capability):
            from .scheduler import DECISION_STARTS

            env = super().native_environment(cc_id, capability)
            namespace, _, name = cc_id.partition('.')
            if namespace != 'factory' or f'{name}.{capability}' not in DECISION_STARTS:
                for key in ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD',
                            'FACTORY_REVIEW_OPENAI_BASE_URL'):
                    env.pop(key, None)
            return env

        def _admit(self, release, capability, inputs):
            if capability not in kits[release]['capabilities']:
                raise CCError('UNKNOWN_CAPABILITY', capability)
            if isinstance(inputs, dict):
                for name in artifact_ports[release][capability]:
                    if name in inputs:
                        self._require_registered_artifact(inputs[name])
            if scheduler:
                return
            with Store(home) as store:
                require_running(store, task_id)
                if node_id:
                    require_binding_current(store, task_id, node_id, pins)
                    if release in extra_releases:
                        from .node_check import _require_active_release
                        from .taskgraph import dispatch_precondition
                        dispatch_precondition(store, task_id, node_id)
                        _require_active_release(release, capability)
            if final and release in bound.values():
                # Native calls are also checked by their task API when they submit a job.
                from .scheduler import check_ceiling
                declaration, _ = self.release(release)
                changes = declaration['capabilities'][capability].get('changes', [])
                check_ceiling(final, declaration['id'], capability, effects=changes)

        def call(self, release, capability, inputs, **options):
            self._admit(release, capability, inputs)
            return super().call(release, capability, inputs, **options)

        def start(self, release, capability, inputs=None, **options):
            self._admit(release, capability, inputs)
            return super().start(release, capability, inputs, **options)

    class ActorCatalog(Catalog):
        dispatch_digest = pins['digest'] if pins else None
        source_claim_context = (Path(home).resolve(), task_id, node_id, workspace) if source_release and not scheduler else None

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
                if not scheduler and graph['nodes']:
                    scope = f'the current dispatch of node {node_id}' if node_id else 'this task-coordination session'
                    raise CCError('UNKNOWN_CC', f'{cc} is unavailable in {scope}. Use cc_list for available capsules '
                                  'and factory.evidence.plan_next to inspect scheduler-bound node work.')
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
        from .actor_source_tools import register
        server = build(catalog)
        register(server, catalog)
        server.run()
    finally:
        catalog.stop_all()


if __name__ == '__main__':
    if sys.argv[1:2] == ['mcp']:
        mcp(sys.argv[2:])
    else:
        sys.exit(main())
