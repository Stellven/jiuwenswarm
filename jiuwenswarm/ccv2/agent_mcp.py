"""MCP front door for agents: discover, read, call, start and stop CCs in a folder.

One stdio server per agent session. It wraps one `Host` (so receipts, call keys
and instance records persist in `--store`) and one folder of CC packages
(`--ccs DIR`, each child holding a `cc.yaml`, optionally with components/*/cc.yaml).

Authority comes only from `--grant` flags and `--workspace`; an agent cannot
widen them. Reading a material never grants execution.
"""
from __future__ import annotations

import argparse
import atexit
import functools
import json
import uuid
from pathlib import Path
from typing import Any

from .ccv2 import CCError, Host, callable_entries, service_entries
from .roles import read_role_metadata

MAX_TEXT = 200_000


class Catalog:
    def __init__(self, ccs, store: Path, grants=(), workspace: Path | None = None):
        self.roots = [Path(c).resolve() for c in ([ccs] if isinstance(ccs, (str, Path)) else ccs)]
        self.ccs = self.roots[0]
        resources = {}
        self.workspace = Path(workspace).resolve() if workspace else None
        if workspace:
            resources['workspace'] = {'kind': 'workspace', 'path': str(Path(workspace).resolve())}
        self.host = Host(store, resources=resources, session_grants=list(grants))
        self.releases: dict[str, str] = {}
        self.errors: dict[str, dict] = {}
        self.owned: dict[str, str] = {}  # instance id -> handle, for instances this session started

    # -- discovery ---------------------------------------------------------
    def scan(self) -> list[dict]:
        self.releases.clear()
        self.errors.clear()
        entries = []
        folders = []
        seen = set()
        for root in self.roots:
            # Only packages and their immediate components; never recurse through payloads.
            candidates = set(root.glob('*/cc.yaml')) | set(root.glob('*/components/*/cc.yaml'))
            for path in sorted(candidates):
                folder = path.parent
                if path.is_file() and folder.resolve() not in seen:
                    seen.add(folder.resolve())
                    folders.append(folder)
        for folder in folders:
            try:
                release = self.host.prepare(folder)
                release = release['release'] if isinstance(release, dict) else release
                declaration, bundle = self.host.release(release)
                try:
                    roles = read_role_metadata(declaration, bundle, legacy=True)
                except ValueError as e:
                    raise CCError('INVALID_ROLES', str(e)) from e
            except CCError as e:
                self.errors[folder.name] = e.record()
                entries.append({'folder': folder.name, 'usable': False, 'error': e.record()})
                continue
            if declaration['id'] in self.releases:
                err = {'code': 'DUPLICATE_ID', 'path': '', 'message': f"{declaration['id']!r} in {folder} duplicates an earlier CC; the earlier one is kept"}
                self.errors[folder.name] = err
                entries.append({'folder': folder.name, 'usable': False, 'error': err})
                continue
            self.releases[declaration['id']] = release
            entries.append(self.summary(declaration, release, folder.name, roles))
        return entries

    @staticmethod
    def summary(declaration: dict, release: str, folder: str, roles=None) -> dict:
        roles = roles or {}
        callable_ = callable_entries(declaration)
        services = service_entries(declaration)
        caps = {}
        for name, cap in declaration.get('capabilities', {}).items():
            role = roles.get('capabilities', {}).get(name, 'tool')
            caps[name] = {
                'kind': 'service' if name in services else 'finite',
                'does': cap.get('does'),
                'takes': sorted(cap.get('takes', {})),
                'gives': sorted(cap.get('gives', {})),
                'needs': cap.get('needs', []),
                'effects': cap.get('changes', []),
                'binding': (declaration['bindings'].get(cap.get('using', 'default')) or {}).get('kind'),
                'module': role['kind'] if isinstance(role, dict) else role,
            }
            if isinstance(role, dict):
                caps[name]['audience'] = role['for']
        materials = declaration.get('materials', {})
        material_roles = roles.get('materials', {})
        return {
            'cc': declaration['id'], 'version': declaration['version'], 'release': release,
            'folder': folder, 'usable': True, 'capabilities': caps,
            'materials': {k: v.get('description') for k, v in materials.items()},
            'material_kinds': {k: material_roles[k]['kind'] if isinstance(material_roles.get(k), dict)
                               else material_roles.get(k, 'reference') for k in materials},
            'material_audiences': {k: material_roles[k]['for'] for k in materials
                                   if isinstance(material_roles.get(k), dict)},
            'callable': sorted(callable_), 'services': sorted(services),
        }

    def release_for(self, cc: str) -> str:
        if cc not in self.releases:
            self.scan()
        if cc not in self.releases:
            raise CCError('UNKNOWN_CC', f'{cc!r} not found in {self.ccs}; known: {sorted(self.releases)}')
        return self.releases[cc]

    def workspace_file(self, path: str) -> Path:
        root = self.workspace
        if root is None:
            raise CCError('NO_WORKSPACE', 'No workspace is configured; artifacts cannot be registered')
        target = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
        if root != target and root not in target.parents:
            raise CCError('OUTSIDE_WORKSPACE', f'{path!r} is outside the workspace')
        if not target.is_file():
            raise CCError('NOT_A_FILE', f'{path!r} is not a file in the workspace')
        return target

    # -- use ---------------------------------------------------------------
    def material(self, cc: str, name: str) -> dict:
        release = self.release_for(cc)
        meta = self.host.material(release, name)
        _, bundle = self.host.release(release)
        path = Path(bundle) / meta['path']
        data = path.read_bytes()
        text = data[:MAX_TEXT].decode('utf-8', errors='replace')
        return {'cc': cc, 'material': name, 'media_type': meta.get('media_type'),
                'description': meta.get('description'), 'truncated': len(data) > MAX_TEXT, 'text': text,
                'authority': 'Reading this grants no execution authority.'}

    def start(self, cc: str, capability: str, inputs: dict | None, key: str | None) -> dict:
        instance = self.host.start(self.release_for(cc), capability, inputs or {}, key=key or str(uuid.uuid4()))
        endpoints = instance.get('endpoints') or {}
        if instance.get('state') == 'running' and endpoints:
            handle = f"env-{instance['id']}"
            self.host.resources[handle] = {'kind': 'environment', 'url': next(iter(endpoints.values())),
                                           'instance': instance['id']}
            instance = dict(instance, handle=handle)
        if instance.get('id') and instance.get('state') in {'running', 'preparing'}:
            self.owned[instance['id']] = instance.get('handle', '')
        return instance

    def stop(self, instance: str) -> dict:
        if instance not in self.owned:
            raise CCError('NOT_OWNED', f'{instance!r} was not started by this session; refusing to stop it')
        result = self.host.stop(instance)
        if result.get('state') == 'stopped':
            self.host.resources.pop(self.owned.pop(instance), None)
        return result

    def stop_all(self) -> None:
        for instance in list(self.owned):
            try:
                self.stop(instance)
            except Exception:
                pass


def build(catalog: Catalog):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP('cc-v2')

    def guarded(fn):
        @functools.wraps(fn)  # keeps the real signature so MCP advertises the right arguments
        def run(*a, **k):
            try:
                return fn(*a, **k)
            except CCError as e:
                return {'error': e.record()}
        return run

    @mcp.tool()
    @guarded
    def cc_list() -> Any:
        """List the Capability Capsules available to this session: their capabilities (finite or service), materials, and whether each declaration is usable. Start here."""
        return {'ccs': catalog.scan(), 'folders': [str(r) for r in catalog.roots],
                'handles': {k: v['kind'] for k, v in catalog.host.resources.items()},
                'note': 'Pass a listed handle name as the value of a handle input (e.g. workspace).'}

    @mcp.tool()
    @guarded
    def cc_describe(cc: str) -> Any:
        """Full normalized declaration of one CC (ports, bindings, effects)."""
        return catalog.host.describe(catalog.release_for(cc))

    @mcp.tool()
    @guarded
    def cc_material(cc: str, material: str) -> Any:
        """Read a passive material (instructions, methodology, reference). Reading it does not authorize running anything."""
        return catalog.material(cc, material)

    @mcp.tool()
    @guarded
    def cc_artifact(path: str) -> Any:
        """Register a file inside the workspace as an artifact ({uri, sha256}) usable as an artifact input. Paths outside the workspace are refused."""
        return catalog.host.put_artifact(catalog.workspace_file(path))

    @mcp.tool()
    @guarded
    def cc_call(cc: str, capability: str, inputs: dict | None = None, key: str | None = None) -> Any:
        """Run a finite capability and return its receipt. Reuse the same `key` to retry without running twice; omit it for a fresh call. A receipt state of failed/blocked/unknown is not a success."""
        return catalog.host.call(catalog.release_for(cc), capability, inputs or {}, key=key or str(uuid.uuid4()))

    @mcp.tool()
    @guarded
    def cc_start(cc: str, capability: str, inputs: dict | None = None, key: str | None = None) -> Any:
        """Start a served capability (native process or image). Returns the instance with native endpoints and, when running, a `handle` you can pass to client CCs. Always cc_stop it when done."""
        return catalog.start(cc, capability, inputs, key)

    @mcp.tool()
    @guarded
    def cc_instance(instance: str) -> Any:
        """Inspect a started instance (state, readiness, endpoints, image identity)."""
        return catalog.host.inspect_instance(instance)

    @mcp.tool()
    @guarded
    def cc_stop(instance: str) -> Any:
        """Stop an instance this session owns and confirm it stopped. A state other than 'stopped' means stop was not confirmed."""
        return catalog.stop(instance)

    return mcp


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--ccs', required=True, action='append', help='folder containing CC packages, including their components/* packages; repeatable')
    p.add_argument('--store', required=True)
    p.add_argument('--grant', action='append', default=[])
    p.add_argument('--workspace', help="path exposed as the 'workspace' handle")
    p.add_argument('--allow-built', action='append', default=[], help='extra CC folder the agent may write into; its CCs run with the same grants as trusted ones')
    a = p.parse_args(argv)
    catalog = Catalog([Path(c) for c in a.ccs + a.allow_built], Path(a.store), a.grant, Path(a.workspace) if a.workspace else None)
    atexit.register(catalog.stop_all)
    try:
        build(catalog).run()
    finally:
        catalog.stop_all()


if __name__ == '__main__':
    main()
