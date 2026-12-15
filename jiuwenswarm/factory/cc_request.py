"""Structured CC Library request contract (``factory.cc-request/1``) and build/reload bridge.

When the Planner detects that a task requirement (such as a ``changed`` part in
``scope.parts`` or an ``intent.contract/2`` obligation) has no capable ``realizable=True``
Capability Capsule in the CC Library, it emits a formal ``cc_request.json`` build
specification and either dispatches it synchronously to ``request_cc`` (validating via
``jiuwenswarm.ccv2.ccv2.load`` and reloading ``plan_catalog.reload``) or parks the run in
``state='awaiting_cc'`` until the CC Library lands the missing module and ``resume()`` is
invoked.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from jiuwenswarm.ccv2.ccv2 import CCError, load as ccv2_load

from . import plan_catalog
from . import requirements as req

SCHEMA = 'factory.cc-request/1'


def _normalize_nearest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items or []:
        cid = str(item.get('capsule') or '').strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append({
            'capsule': cid,
            'realizable': bool(item.get('realizable', False)),
            'reason_insufficient': str(item.get('reason_insufficient') or 'Does not cover the requested capability.'),
        })
    return out


def _gap_obligations(part_name: str, gap_entry: dict[str, Any], ob_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    raw_obs = gap_entry.get('obligations') or []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_obs:
        if isinstance(item, dict):
            oid = str(item.get('id') or '')
            stmt = str(item.get('statement') or oid)
            form = str(item.get('form') or 'provide')
        else:
            oid = str(item)
            src = ob_by_id.get(oid) or {}
            stmt = str(src.get('statement') or oid)
            form = str(src.get('form') or 'provide')
        if oid and oid not in seen:
            seen.add(oid)
            out.append({'id': oid, 'form': form, 'statement': stmt})
    if not out and part_name:
        for oid, src in ob_by_id.items():
            src_part = str(((src.get('from') or {}).get('part')) or '')
            if src_part == part_name or part_name in str(src.get('statement') or ''):
                seen.add(oid)
                out.append({'id': oid, 'form': str(src.get('form') or 'provide'), 'statement': str(src.get('statement') or oid)})
    return out


def build_request(
    task_input: dict[str, Any],
    selection: dict[str, Any],
    catalog: dict[str, Any],
    *,
    model_gaps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct a ``factory.cc-request/1`` payload from host + optional model gap reports."""
    engine = req.engine_info(task_input)
    model = req.model_info(task_input)
    target = req.target_info(task_input)
    ec = req.constraints_info(task_input)
    raw_machine = ((task_input.get('subject') or {}).get('machine') or {})
    raw_platform = raw_machine.get('platform') if isinstance(raw_machine.get('platform'), dict) else {}

    obs_list = req.obligations_list(task_input)
    ob_by_id = {str(o['id']): o for o in obs_list if isinstance(o, dict) and o.get('id')}
    _, _, all_parts = req.scope_parts(task_input)
    parts_by_name = {str(p.get('node_type')): p for p in all_parts if p.get('node_type')}

    host_gaps = list(selection.get('missing_capabilities') or [])
    merged_by_part: dict[str, dict[str, Any]] = {}

    for src in [*host_gaps, *(model_gaps or [])]:
        if not isinstance(src, dict):
            continue
        part = str(src.get('part') or src.get('node_type') or 'capability_gap').strip()
        pmeta = parts_by_name.get(part) or {}
        pchange = pmeta.get('change') if isinstance(pmeta.get('change'), dict) else {}

        existing = merged_by_part.get(part)
        requested_feature = str(
            src.get('requested_feature')
            or (pchange.get('form_added') if isinstance(pchange, dict) else '')
            or src.get('why')
            or part
        )
        required_behavior = str(
            src.get('required_behavior')
            or src.get('why')
            or pmeta.get('why')
            or pmeta.get('meaning')
            or requested_feature
        )
        obs_entries = _gap_obligations(part, src, ob_by_id)
        nearest = _normalize_nearest(list(src.get('nearest_existing_ccs') or []))

        if existing is None:
            merged_by_part[part] = {
                'part': part,
                'requested_feature': requested_feature,
                'change': pchange or src.get('change') or ({'form_added': requested_feature} if requested_feature else {}),
                'required_behavior': (
                    f'{required_behavior} Must stay off by default behind an independent toggle with '
                    'byte-identical fallback and emit activation/stats trace markers when enabled.'
                ) if 'default' not in required_behavior.lower() else required_behavior,
                'obligations': obs_entries,
                'nearest_existing_ccs': nearest,
            }
        else:
            seen_oids = {o['id'] for o in existing['obligations']}
            for o in obs_entries:
                if o['id'] not in seen_oids:
                    existing['obligations'].append(o)
                    seen_oids.add(o['id'])
            existing['nearest_existing_ccs'] = _normalize_nearest(existing['nearest_existing_ccs'] + nearest)

    gaps = list(merged_by_part.values())
    blocked_obligations = list(dict.fromkeys(
        o['id'] for g in gaps for o in g.get('obligations', []) if o.get('id')
    ))

    # Extract touches hints from existing realizable capsules on the same engine revision cleanly.
    known_subpaths = sorted({
        t
        for c in (catalog.get('capsules') or {}).values()
        for t in ((c.get('component') or {}).get('touches') or [])
    })[:24]

    return {
        'schema': SCHEMA,
        'request_id': f'ccreq-{uuid.uuid4().hex[:12]}',
        'task_id': req.input_id(task_input) or 'task',
        'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'subject': {
            'engine': {
                'name': engine['name'],
                'repository': engine['repository'],
                'revision': engine['revision'],
                'known_source_subpaths': known_subpaths,
            },
            'model': {
                'name': model['name'],
                'checkpoint': model['checkpoint'],
                'manifest': model['manifest'],
                'format': model['format'],
            },
            'machine': {
                'name': target['machine'],
                'profile': target['profile'],
                'hardware': target['hardware'],
                'arch': target['arch'],
                'gpu': target['gpu'],
                'cuda': target['cuda'],
                'sm': target['sm'],
                'unified_memory': target['unified_memory'],
                'allocatable_pools': list(raw_platform.get('allocatable_pools') or []),
            },
        },
        'allowed_effects': list(ec['allowed_effects']),
        'execution_constraints': dict(task_input.get('execution_constraints') or {
            'allowed_effects': ec['allowed_effects'],
            'budget': ec['budget'],
            'operational_notes': ec['operational_notes'],
        }),
        'gaps': gaps,
        'missing_capabilities': [g['part'] for g in gaps],
        'blocked_obligations': blocked_obligations,
        'target_cc_contract': {
            'cc_version': '2',
            'required_files': [
                'cc.yaml',
                'components/<component_name>/component.yaml',
                'ONTOLOGY.yaml',
                'GUIDE.md',
                'METHOD.md',
                'tests/',
            ],
            'required_capabilities': {
                'verify': {
                    'does': 'Verify candidate diff scope, default-off gate parity, activation markers, and syntax/build checks.',
                    'changes': [e for e in ('workspace.read', 'process.exec') if e in set(ec['allowed_effects'])],
                },
            },
            'component_spec_requirements': {
                'kind': 'builder_spec',
                'base_commit': engine['revision'],
                'target_cuda_arch': f"sm_{target['sm']}" if target.get('sm') else None,
                'target_arch': 'aarch64' if target['arch'] == 'arm64' else target['arch'],
            },
            'validation_entrypoint': 'jiuwenswarm.ccv2.ccv2.load(<bundle>/cc.yaml)',
        },
    }


def _extract_bundle_dirs(result: Any, cc_root: Path | None) -> tuple[list[Path], list[str]]:
    """Collect candidate CC bundle directories returned by ``request_cc`` or present under ``cc_root``."""
    dirs: list[Path] = []
    missing_paths: list[str] = []

    def _add_candidate(val: Any) -> None:
        if not isinstance(val, (str, os.PathLike)):
            return
        p = Path(val).expanduser()
        cand = p.parent if p.name == 'cc.yaml' else p
        if (cand / 'cc.yaml').is_file():
            dirs.append(cand)
        else:
            missing_paths.append(str(val))

    if isinstance(result, (str, os.PathLike)):
        _add_candidate(result)
    elif isinstance(result, dict):
        for key in ('cc_path', 'bundle_path', 'bundle_dir', 'path'):
            _add_candidate(result.get(key))
        for key in ('bundle_paths', 'bundles', 'cc_paths', 'manifests'):
            raw_list = result.get(key)
            if isinstance(raw_list, list):
                for val in raw_list:
                    _add_candidate(val)
    if cc_root is not None and Path(cc_root).is_dir():
        for manifest in sorted(Path(cc_root).glob('*/cc.yaml')):
            if manifest.parent not in dirs:
                dirs.append(manifest.parent)
    seen: set[Path] = set()
    unique: list[Path] = []
    for d in dirs:
        rd = d.resolve()
        if rd not in seen and (rd / 'cc.yaml').is_file():
            seen.add(rd)
            unique.append(rd)
    return unique, missing_paths


def is_pending_response(result: Any) -> bool:
    """True when ``request_cc`` indicates async/manual queuing rather than completed installation."""
    if result is None:
        return True
    if isinstance(result, dict):
        status = str(result.get('status') or '').strip().lower()
        if status in {'pending', 'accepted', 'queued', 'awaiting_cc'}:
            return True
    return False


def validate_and_reload(
    result: Any,
    cc_root: Path | str | None,
    *,
    previous_catalog: dict[str, Any] | None = None,
    qualified_capsules: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Validate installed CCv2 bundle(s) via ``ccv2.load`` and reload ``plan_catalog``."""
    effective_root = cc_root
    if effective_root is None and isinstance(result, dict) and result.get('cc_root'):
        effective_root = Path(result['cc_root'])
    root_path = Path(effective_root).resolve() if effective_root is not None else None
    bundle_dirs, missing_paths = _extract_bundle_dirs(result, root_path)
    problems: list[str] = [f'CC bundle path does not contain cc.yaml: {p}' for p in missing_paths]
    validated_ids: list[str] = []

    for bdir in bundle_dirs:
        manifest = bdir / 'cc.yaml'
        try:
            decl = ccv2_load(manifest)
            validated_ids.append(str(decl['id']))
        except (CCError, ValueError, OSError) as exc:
            problems.append(f'ccv2.load({manifest}) failed: {exc}')

    reload_roots: list[Path] = []
    if root_path is not None:
        reload_roots.append(root_path)
    for bdir in bundle_dirs:
        if bdir.parent not in reload_roots:
            reload_roots.append(bdir.parent)

    catalog = plan_catalog.reload(reload_roots if reload_roots else None, qualified=qualified_capsules)
    prev_ids = set((previous_catalog or {}).get('capsules', {}).keys())

    explicit_ids: list[str] = []
    if isinstance(result, dict) and result.get('cc_id'):
        cid = str(result['cc_id'])
        explicit_ids.append(cid)
        if cid not in validated_ids:
            validated_ids.append(cid)

    # When resuming with result=None (no active CC builder payload), only verify cc.yaml
    # integrity for overlay bundles; do not fail built-in or helper capsules for realizable=False.
    if result is None and previous_catalog is None:
        for cid in validated_ids:
            if cid not in catalog['capsules']:
                problems.append(f'CC {cid!r} not visible in reloaded catalog')
        return catalog, validated_ids, problems

    if not validated_ids and previous_catalog is not None:
        validated_ids = sorted(set(catalog['capsules']) - prev_ids)

    check_realizable = set(explicit_ids) | (set(validated_ids) - prev_ids if previous_catalog is not None else set(validated_ids))
    for cid in validated_ids:
        entry = catalog['capsules'].get(cid)
        if not entry:
            problems.append(f'CC {cid!r} not visible in reloaded catalog')
        elif cid in check_realizable and not entry.get('realizable'):
            problems.append(f'CC {cid!r} loaded but realizable=False (needs builder_spec component.yaml + verify)')

    return catalog, validated_ids, problems


def default_request_cc(cc_request: dict[str, Any], cc_root: Path | str | None = None) -> dict[str, Any]:
    """Default CC Library bridge: dispatch to configured endpoint if set, otherwise queue as pending."""
    cmd = os.environ.get('FACTORY_CC_BUILDER_CMD', '').strip()
    if cmd:
        timeout_s = max(1, int(os.environ.get('FACTORY_CC_BUILDER_TIMEOUT_S', '300')))
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                input=json.dumps(cc_request),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env={**os.environ, **({'FACTORY_CC_ROOT': str(cc_root)} if cc_root else {})},
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                'status': 'pending',
                'request_id': cc_request['request_id'],
                'error': f'FACTORY_CC_BUILDER_CMD timed out after {timeout_s}s',
            }
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        return {
            'status': 'pending',
            'request_id': cc_request['request_id'],
            'error': f'FACTORY_CC_BUILDER_CMD exited {proc.returncode}: {(proc.stderr or proc.stdout)[:200]}',
        }

    url = os.environ.get('FACTORY_CC_BUILDER_URL', '').strip()
    if url:
        body = json.dumps({'cc_request': cc_request, 'cc_root': str(cc_root) if cc_root else None}).encode('utf-8')
        request = urllib.request.Request(
            url,
            data=body,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                parsed = json.loads(resp.read().decode('utf-8'))
                if isinstance(parsed, dict):
                    return parsed
                return {
                    'status': 'pending',
                    'request_id': cc_request['request_id'],
                    'error': 'CC builder endpoint returned non-object JSON payload',
                }
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            return {
                'status': 'pending',
                'request_id': cc_request['request_id'],
                'error': f'CC builder endpoint unreachable: {exc}',
            }

    return {
        'status': 'pending',
        'request_id': cc_request['request_id'],
        'queued': True,
        'reason': 'No automated CC Library builder attached; awaiting CC construction and resume.',
    }
