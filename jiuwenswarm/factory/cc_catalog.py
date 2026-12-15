"""Unified CC Factory Catalog, Per-CC ROI Scorecard, and External-Repo CCv2 Ingestion (#291).

Read-only catalog discovery scans the canonical ``jiuwenswarm/factory/ccs/`` root,
optional legacy catalog roots, and any sealed CCv2 releases and
qualification receipts in the Cockpit store, computes deterministic per-CC ROI
metrics across certified waves, and cross-links read-only RSI diagnosis/repair
receipts without modifying ``packages/software-factory-rsi/``.

Operator-gated external-repo ingestion delegates qualification and sealing to
``jiuwenswarm.factory.cc_factory.run`` and returns a draft CCv2 package preview.
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from jiuwenswarm.ccv2.ccv2 import Host

from . import cc_factory
from .store import Store

SCHEMA_CATALOG = 'cockpit.cc_factory.catalog/1'
SCHEMA_INGEST = 'cockpit.cc_factory.ingest_preview/1'
SAFE_RECEIPT_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
REPO_ROOT = Path(__file__).resolve().parents[2]
CCS_ROOT = REPO_ROOT / 'jiuwenswarm' / 'factory' / 'ccs'
CAPABILITY_CAPSULES_ROOT = REPO_ROOT / 'jiuwenswarm' / 'factory' / 'capability_capsules'

EXTERNAL_REPO_PRESETS: list[dict[str, Any]] = [
    {
        'id': 'llamacpp_kv_budget',
        'label': 'llama.cpp PR · KV Slot Accounting',
        'locator': 'https://github.com/ggml-org/llama.cpp',
        'license': 'MIT',
        'file': 'src/llama-kv-cache.cpp',
        'cc_id': 'runtime.kv_slot_accounting',
        'target': 'serving.kv_slot_accounting',
        'version': '1.0.0',
        'symbol': 'llama_kv_cell_budget',
        'profile_bindings': ['bluezone-sm89', 'spark-gb10'],
        'changes': 'Clamp positive KV cell reservations and compute complete page-aligned blocks.',
        'preserves': 'Preserve exact greedy token parity and non-negative KV allocation bounds.',
        'operations': {
            'reserve_cells': 'Clamp KV cell reservation at zero for non-negative capacity.',
            'aligned_pages': 'Compute complete KV cache pages by floor division.',
        },
        'reference_programs': {
            'reserve_cells': {'max': [{'get': ['tokens']}, {'value': 0}]},
            'aligned_pages': {'floor_div': [{'get': ['tokens']}, {'get': ['page_size']}]},
        },
        'training': [
            {'id': 'kv-reserve-pos', 'operation': 'reserve_cells', 'argument': {'tokens': 256}, 'expected': 256},
            {'id': 'kv-pages-train', 'operation': 'aligned_pages', 'argument': {'tokens': 512, 'page_size': 64}, 'expected': 8},
        ],
        'held_out': [
            {'id': 'kv-reserve-neg', 'operation': 'reserve_cells', 'argument': {'tokens': -12}, 'expected': 0},
            {'id': 'kv-pages-held', 'operation': 'aligned_pages', 'argument': {'tokens': 1000, 'page_size': 64}, 'expected': 15},
        ],
    },
    {
        'id': 'cutlass_tile_sched',
        'label': 'CUTLASS · SM89 Tile Wave Partition',
        'locator': 'https://github.com/NVIDIA/cutlass',
        'license': 'BSD-3-Clause',
        'file': 'include/cutlass/gemm/kernel/tile_scheduler.hpp',
        'cc_id': 'kernel.sm89_tile_partition',
        'target': 'kernel.sm89_tile_partition',
        'version': '1.0.0',
        'symbol': 'sm89_persistent_tile_waves',
        'profile_bindings': ['bluezone-sm89'],
        'changes': 'Compute persistent CTA wave counts for RTX 4080 SUPER sm_89 GEMV tiles.',
        'preserves': 'Preserve exact FP16/Q4_K_M accumulation order across CTAs.',
        'operations': {
            'cta_waves': 'Compute full persistent CTA waves across SM budget.',
            'tail_tiles': 'Clamp remaining tail tiles at zero.',
        },
        'reference_programs': {
            'cta_waves': {'floor_div': [{'get': ['tiles']}, {'get': ['sms']}]},
            'tail_tiles': {'max': [{'get': ['remainder']}, {'value': 0}]},
        },
        'training': [
            {'id': 'sm89-waves-t1', 'operation': 'cta_waves', 'argument': {'tiles': 320, 'sms': 80}, 'expected': 4},
            {'id': 'sm89-tail-t2', 'operation': 'tail_tiles', 'argument': {'remainder': 16}, 'expected': 16},
        ],
        'held_out': [
            {'id': 'sm89-waves-h1', 'operation': 'cta_waves', 'argument': {'tiles': 500, 'sms': 80}, 'expected': 6},
            {'id': 'sm89-tail-h2', 'operation': 'tail_tiles', 'argument': {'remainder': -4}, 'expected': 0},
        ],
    },
    {
        'id': 'flashinfer_paged_decode',
        'label': 'FlashInfer · Paged Attention Batch Split',
        'locator': 'https://github.com/flashinfer-ai/flashinfer',
        'license': 'Apache-2.0',
        'file': 'include/flashinfer/attention/decode.cuh',
        'cc_id': 'attention.flashinfer_paged_split',
        'target': 'attention.paged_decode_split',
        'version': '1.0.0',
        'symbol': 'paged_kv_split_k',
        'profile_bindings': ['bluezone-sm89', 'spark-gb10'],
        'changes': 'Partition paged KV blocks into balanced split-K chunks for decode attention.',
        'preserves': 'Preserve exact log-sum-exp reduction and greedy token parity.',
        'operations': {
            'split_chunks': 'Compute balanced split-K chunk count for paged decode.',
            'clamp_pages': 'Clamp paged KV request count at zero.',
        },
        'reference_programs': {
            'split_chunks': {'max': [{'floor_div': [{'get': ['kv_pages']}, {'get': ['min_pages']}]}, {'value': 1}]},
            'clamp_pages': {'max': [{'get': ['kv_pages']}, {'value': 0}]},
        },
        'training': [
            {'id': 'fi-split-t1', 'operation': 'split_chunks', 'argument': {'kv_pages': 32, 'min_pages': 8}, 'expected': 4},
            {'id': 'fi-clamp-t2', 'operation': 'clamp_pages', 'argument': {'kv_pages': 16}, 'expected': 16},
        ],
        'held_out': [
            {'id': 'fi-split-h1', 'operation': 'split_chunks', 'argument': {'kv_pages': 4, 'min_pages': 8}, 'expected': 1},
            {'id': 'fi-clamp-h2', 'operation': 'clamp_pages', 'argument': {'kv_pages': -2}, 'expected': 0},
        ],
    },
]


def _iso_utc(ts: float | None = None) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts if ts is not None else time.time()))


def _hash_bundle_dir(bundle_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest over a capsule directory (or SHA256SUMS if present)."""
    sums = bundle_dir / 'SHA256SUMS'
    if sums.is_file() and not sums.is_symlink():
        try:
            raw = sums.read_bytes()
            if raw.strip():
                return hashlib.sha256(raw).hexdigest()
        except OSError:
            pass
    h = hashlib.sha256()
    key_files = ('cc.yaml', 'manifest.yaml', 'METHOD.md', 'CHECKER.md', 'SKILL.md', 'roles.json', 'run.py')
    hashed_any = False
    for name in key_files:
        fp = bundle_dir / name
        if fp.is_file() and not fp.is_symlink():
            try:
                h.update(name.encode('utf-8'))
                h.update(b'\0')
                h.update(fp.read_bytes())
                h.update(b'\0')
                hashed_any = True
            except OSError:
                continue
    if not hashed_any:
        h.update(bundle_dir.name.encode('utf-8'))
    return h.hexdigest()


def _parse_yaml_safe(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        if path.stat().st_size > 262_144:
            return {}
        doc = yaml.safe_load(path.read_text(encoding='utf-8'))
        return doc if isinstance(doc, dict) else {}
    except (OSError, yaml.YAMLError, ValueError):
        return {}


def _infer_profile_bindings(doc: dict[str, Any], dir_name: str, manifest: dict[str, Any]) -> list[str]:
    explicit = doc.get('profile_bindings') or manifest.get('profile_bindings')
    bindings: list[str] = []
    if isinstance(explicit, list):
        for item in explicit:
            if isinstance(item, str) and item.strip():
                bindings.append(item.strip())
            elif isinstance(item, dict):
                target = item.get('target_profile') or item.get('profile') or item.get('op_type')
                if isinstance(target, str) and target.strip():
                    bindings.append(target.strip())
    elif isinstance(explicit, dict):
        if 'hardware_targets' in explicit:
            return _infer_profile_bindings({'profile_bindings': explicit['hardware_targets']}, dir_name, {})
        for k in explicit:
            if isinstance(k, str) and k.strip():
                bindings.append(k.strip())
    if bindings:
        return sorted(set(bindings))

    text = f"{dir_name} {doc.get('id', '')} {json.dumps(doc.get('capabilities', {}), default=str)}".lower()
    inferred: list[str] = []
    if any(k in text for k in ('sm89', 'bluezone', 'granite', 'mamba', 'cuda', 'gpu', 'moe', 'speculative', 'rmsnorm', 'roofline')):
        inferred.append('bluezone-sm89')
    if any(k in text for k in ('spark', 'gb10', 'mimo', 'sm121', 'mxfp4', 'iq2_xs', 'roofline')):
        inferred.append('spark-gb10')
    if not inferred:
        inferred.append('generic')
    return sorted(set(inferred))


def _scan_capsule_root(root: Path, root_kind: str, *, archived: bool = False) -> list[dict[str, Any]]:
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name.startswith('.') or child.name == '__pycache__':
            continue
        if child.name == 'archived' and child.is_dir() and not archived:
            entries.extend(_scan_capsule_root(child, root_kind, archived=True))
            continue
        if not child.is_dir():
            continue
        is_symlink = child.is_symlink()
        resolved = child.resolve()
        cc_yaml = _parse_yaml_safe(resolved / 'cc.yaml')
        manifest_yaml = _parse_yaml_safe(resolved / 'manifest.yaml')
        if not cc_yaml and not (resolved / 'METHOD.md').is_file() and not (resolved / 'run.py').is_file():
            continue

        cc_id = str(cc_yaml.get('id') or manifest_yaml.get('id') or child.name)
        version = str(cc_yaml.get('version') or manifest_yaml.get('version') or '1.0.0')
        caps_raw = cc_yaml.get('capabilities') if isinstance(cc_yaml.get('capabilities'), dict) else {}
        cap_names = sorted(str(k) for k in caps_raw.keys())
        first_desc = ''
        for v in caps_raw.values():
            if isinstance(v, dict) and isinstance(v.get('does'), str) and v['does'].strip():
                first_desc = v['does'].strip()
                break
        if not first_desc and isinstance(cc_yaml.get('description'), str):
            first_desc = cc_yaml['description'].strip()

        status_raw = str(cc_yaml.get('status') or manifest_yaml.get('status') or '').lower().strip()
        is_archived = archived or status_raw in {'archived', 'deprecated', 'retired'}

        entries.append({
            'id': cc_id,
            'dir_name': child.name,
            'version': version,
            'root_kind': root_kind,
            'is_symlink_bridge': is_symlink,
            'status': 'archived' if is_archived else 'active',
            'profile_bindings': _infer_profile_bindings(cc_yaml, child.name, manifest_yaml),
            'sealed_sha256': _hash_bundle_dir(resolved),
            'capabilities': cap_names,
            'description': first_desc or f'Capability capsule ({root_kind}/{child.name})',
            'has_checker': (resolved / 'CHECKER.md').is_file(),
            'has_method': (resolved / 'METHOD.md').is_file(),
            'has_run_py': (resolved / 'run.py').is_file(),
        })
    return entries


def _compute_roi_by_cc(waves: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate per-CC telemetry across certified waves."""
    stats: dict[str, dict[str, Any]] = {}

    def _bucket(key: str) -> dict[str, Any]:
        return stats.setdefault(key, {
            'dispatches': 0,
            'build_passes': 0,
            'parity_passes': 0,
            'parity_total': 0,
            'tok_s_deltas': [],
            'best_speedup': None,
            'last_win_wave': None,
            'actions': [],
        })

    for wave in waves:
        if not isinstance(wave, dict):
            continue
        wave_id = str(wave.get('wave_id') or '')
        stock_decode = wave.get('stock_baseline_decode')
        candidates = wave.get('candidates') if isinstance(wave.get('candidates'), list) else []
        cc_actions = wave.get('cc_actions') if isinstance(wave.get('cc_actions'), list) else []

        # Track explicit cc_actions telemetry
        for act in cc_actions:
            if not isinstance(act, dict):
                continue
            cc_key = str(act.get('cc') or '').strip()
            if not cc_key:
                continue
            b = _bucket(cc_key)
            b['dispatches'] += 1
            b['build_passes'] += 1
            action_name = str(act.get('action') or 'upgrade')
            b['actions'].append(action_name)
            best_dec = wave.get('best_decode_tok_s')
            if isinstance(best_dec, (int, float)) and isinstance(stock_decode, (int, float)):
                b['tok_s_deltas'].append(round(float(best_dec) - float(stock_decode), 2))
            best_spx = wave.get('best_speedup_x')
            if isinstance(best_spx, (int, float)):
                if b['best_speedup'] is None or float(best_spx) > b['best_speedup']:
                    b['best_speedup'] = round(float(best_spx), 3)
                if float(best_spx) > 1.0:
                    b['last_win_wave'] = wave_id
            # Count wave parity rate only across candidates attributed to this CC (or all if unattributed)
            eval_cands = [c for c in candidates if isinstance(c, dict) and not c.get('control') and c.get('evaluated')]
            matched_cands = [
                c for c in eval_cands
                if cc_key in ((c.get('stack') or {}).values() if isinstance(c.get('stack'), dict) else ())
            ]
            if matched_cands:
                # Candidate loop below will record exact candidate-level parity; avoid double-counting
                pass
            elif eval_cands:
                b['parity_total'] += len(eval_cands)
                b['parity_passes'] += sum(1 for c in eval_cands if c.get('parity') is True)

        # Also infer telemetry from candidate stacks (C/D/R tags)
        for cand in candidates:
            if not isinstance(cand, dict) or cand.get('control'):
                continue
            stack = cand.get('stack') if isinstance(cand.get('stack'), dict) else {}
            for slot_val in (stack.get('C'), stack.get('R')):
                if not isinstance(slot_val, str) or not slot_val.strip() or slot_val.strip().lower() == 'stock':
                    continue
                b = _bucket(slot_val.strip())
                b['dispatches'] += 1
                if cand.get('evaluated'):
                    b['build_passes'] += 1
                if cand.get('parity') is not None:
                    b['parity_total'] += 1
                    if cand.get('parity') is True:
                        b['parity_passes'] += 1
                dec = cand.get('decode_tok_s')
                if isinstance(dec, (int, float)) and isinstance(stock_decode, (int, float)):
                    b['tok_s_deltas'].append(round(float(dec) - float(stock_decode), 2))
                spx = cand.get('speedup_x')
                if isinstance(spx, (int, float)):
                    if b['best_speedup'] is None or float(spx) > b['best_speedup']:
                        b['best_speedup'] = round(float(spx), 3)
                    if cand.get('eligible') and float(spx) > 1.0:
                        b['last_win_wave'] = wave_id

    result: dict[str, dict[str, Any]] = {}
    for cc_key, b in stats.items():
        dispatches = b['dispatches']
        build_rate = round(b['build_passes'] / dispatches, 3) if dispatches > 0 else None
        parity_rate = round(b['parity_passes'] / b['parity_total'], 3) if b['parity_total'] > 0 else None
        med_delta = round(float(statistics.median(b['tok_s_deltas'])), 2) if b['tok_s_deltas'] else None

        if parity_rate is not None and parity_rate < 0.5:
            rec = 'repair'
        elif med_delta is not None and med_delta > 5.0 and (parity_rate is None or parity_rate >= 0.8):
            rec = 'promote'
        elif dispatches == 0:
            rec = 'keep'
        elif med_delta is not None and med_delta <= 0 and not b['last_win_wave']:
            rec = 'archive'
        else:
            rec = 'keep'

        result[cc_key] = {
            'dispatches': dispatches,
            'build_pass_rate': build_rate,
            'parity_pass_rate': parity_rate,
            'median_tok_s_delta': med_delta,
            'best_speedup': b['best_speedup'],
            'last_win_wave': b['last_win_wave'],
            'recommended_action': rec,
        }
    return result


def _match_roi(entry: dict[str, Any], roi_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    candidates = [
        entry['id'],
        entry['dir_name'],
        entry['id'].split('.')[-1],
    ]
    for key in candidates:
        if key in roi_map:
            return roi_map[key]
    # Substring match for stack aliases like bigjump_12patch / spec_m6
    low_id = entry['id'].lower()
    low_dir = entry['dir_name'].lower()
    for key, metrics in roi_map.items():
        kl = key.lower()
        if kl in low_id or kl in low_dir or low_dir in kl:
            return metrics
    return {
        'dispatches': 0,
        'build_pass_rate': None,
        'parity_pass_rate': None,
        'median_tok_s_delta': None,
        'best_speedup': None,
        'last_win_wave': None,
        'recommended_action': 'archive' if entry['status'] == 'archived' else 'keep',
    }


def _extract_rsi_repair_links(rsi_loop: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Read-only extraction of RSI diagnoses and patch handoffs referencing CCs."""
    if not isinstance(rsi_loop, dict):
        return []
    links: list[dict[str, Any]] = []
    for diag in rsi_loop.get('diagnoses') or []:
        if not isinstance(diag, dict):
            continue
        blob = json.dumps(diag, default=str).lower()
        links.append({
            'kind': 'rsi_diagnosis',
            'diagnosis_id': str(diag.get('diagnosis_id') or diag.get('id') or diag.get('case_id') or 'diag'),
            'state': str(diag.get('state') or diag.get('status') or 'open'),
            'summary': str(diag.get('summary') or diag.get('title') or diag.get('question') or '')[:200],
            'target_cc': str(diag.get('cc_id') or diag.get('target_cc') or diag.get('capsule_id') or ''),
            'patch_receipt': diag.get('patch_receipt') or diag.get('release_digest') or None,
            '_blob': blob,
        })
    for handoff in rsi_loop.get('report_handoffs') or []:
        if not isinstance(handoff, dict):
            continue
        state = str(handoff.get('state') or '')
        if state.lower() in {'', 'completed', 'closed'}:
            continue
        blob = json.dumps(handoff, default=str).lower()
        links.append({
            'kind': 'rsi_handoff',
            'diagnosis_id': str(handoff.get('handoff_id') or handoff.get('report_id') or 'handoff'),
            'state': state,
            'summary': str(handoff.get('reason') or handoff.get('summary') or f'RSI handoff ({state})')[:200],
            'target_cc': str(handoff.get('cc_id') or handoff.get('capsule_id') or ''),
            'patch_receipt': handoff.get('report_sha256') or None,
            '_blob': blob,
        })
    return links


def _load_qualification_receipts(receipt_dirs: list[Path]) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in receipt_dirs:
        rdir = base / 'cc_factory_receipts'
        if not rdir.is_dir() or rdir.is_symlink():
            continue
        for fp in sorted(rdir.glob('*.json'), key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True):
            if fp.is_symlink() or not fp.is_file():
                continue
            try:
                if fp.stat().st_size > 262_144:
                    continue
                doc = json.loads(fp.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            rid = str(doc.get('receipt_id') or fp.stem)
            if rid in seen:
                continue
            seen.add(rid)
            receipts.append(doc)
    return receipts[:40]


def build_cc_factory_catalog(
    *,
    waves: list[dict[str, Any]] | None = None,
    rsi_loop: dict[str, Any] | None = None,
    receipt_dirs: list[Path] | None = None,
    ccs_root: Path | None = None,
    capability_capsules_root: Path | None = None,
    operator_enabled: bool = True,
) -> dict[str, Any]:
    """Build the unified Cockpit CC Factory Catalog + ROI Scorecard + Qualification Receipts payload."""
    ccs_entries = _scan_capsule_root(ccs_root or CCS_ROOT, 'ccs')
    cap_entries = _scan_capsule_root(capability_capsules_root or CAPABILITY_CAPSULES_ROOT, 'capability_capsules')

    # Deduplicate by canonical id (preferring non-symlink entries)
    by_id: dict[str, dict[str, Any]] = {}
    for entry in (*cap_entries, *ccs_entries):
        existing = by_id.get(entry['id'])
        if existing is None or (existing.get('is_symlink_bridge') and not entry.get('is_symlink_bridge')):
            by_id[entry['id']] = entry

    receipts = _load_qualification_receipts(receipt_dirs or [])
    for rec in receipts:
        cc_id = str(rec.get('cc_id') or '').strip()
        if not cc_id:
            continue
        if cc_id not in by_id:
            by_id[cc_id] = {
                'id': cc_id,
                'dir_name': cc_id,
                'version': str(rec.get('version') or '1.0.0'),
                'root_kind': 'store_ccv2',
                'is_symlink_bridge': False,
                'status': 'experimental' if rec.get('outcome') == 'experimental_admitted' else 'archived',
                'profile_bindings': rec.get('profile_bindings') or ['generic'],
                'sealed_sha256': str(rec.get('sealed_sha256') or ''),
                'capabilities': sorted((rec.get('operations') or {}).keys()) if isinstance(rec.get('operations'), dict) else [],
                'description': str(rec.get('changes') or 'External-repo ingested CCv2 candidate'),
                'has_checker': True,
                'has_method': True,
                'has_run_py': True,
            }

    roi_map = _compute_roi_by_cc(waves or [])
    rsi_links = _extract_rsi_repair_links(rsi_loop)
    receipts_by_cc: dict[str, dict[str, Any]] = {}
    for rec in receipts:
        cid = str(rec.get('cc_id') or '')
        if cid and cid not in receipts_by_cc:
            receipts_by_cc[cid] = rec

    catalog_rows: list[dict[str, Any]] = []
    for entry in sorted(by_id.values(), key=lambda r: (r['status'] == 'archived', r['id'])):
        roi = _match_roi(entry, roi_map)
        matched_rsi = None
        for link in rsi_links:
            target = link['target_cc'].lower()
            if (target and (target == entry['id'].lower() or target == entry['dir_name'].lower())) or (
                entry['dir_name'].lower() in link['_blob'] or entry['id'].lower() in link['_blob']
            ):
                matched_rsi = {k: v for k, v in link.items() if k != '_blob'}
                break

        status = entry['status']
        if matched_rsi and status != 'archived':
            status = 'under_repair'
        elif roi['recommended_action'] == 'repair' and status == 'active':
            status = 'under_repair'

        qual = receipts_by_cc.get(entry['id'])
        qualification_summary = (
            {
                'receipt_id': qual.get('receipt_id'),
                'outcome': qual.get('outcome'),
                'verdict': qual.get('qualification_verdict'),
                'release_digest': qual.get('sealed_sha256'),
                'recorded_at': qual.get('recorded_at'),
                'parity_summary': qual.get('parity_summary'),
                'source_locator': (qual.get('source_provenance') or {}).get('locator'),
            }
            if qual
            else {
                'receipt_id': None,
                'outcome': 'sealed_catalog' if entry['has_checker'] and entry['has_method'] else 'unqualified',
                'verdict': 'passed' if entry['has_checker'] and entry['has_method'] else 'pending',
                'release_digest': entry['sealed_sha256'],
                'recorded_at': None,
                'parity_summary': None,
                'source_locator': f"repo:{entry['root_kind']}/{entry['dir_name']}",
            }
        )

        catalog_rows.append({
            **entry,
            'status': status,
            'roi': roi,
            'qualification': qualification_summary,
            'rsi_repair': matched_rsi,
        })

    active_count = sum(1 for r in catalog_rows if r['status'] == 'active')
    archived_count = sum(1 for r in catalog_rows if r['status'] == 'archived')
    repair_count = sum(1 for r in catalog_rows if r['status'] == 'under_repair')
    experimental_count = sum(1 for r in catalog_rows if r['status'] == 'experimental')

    return {
        'schema': SCHEMA_CATALOG,
        'generated_at_iso': _iso_utc(),
        'operator_enabled': operator_enabled,
        'summary': {
            'total_count': len(catalog_rows),
            'active_count': active_count,
            'archived_count': archived_count,
            'under_repair_count': repair_count,
            'experimental_count': experimental_count,
            'qualified_receipt_count': len(receipts),
            'rsi_repair_link_count': sum(1 for r in catalog_rows if r['rsi_repair'] is not None),
        },
        'entries': catalog_rows,
        'receipts': receipts,
        'presets': EXTERNAL_REPO_PRESETS,
    }


def _deterministic_recipe_runner(spec_target: dict[str, Any]):
    """Deterministic in-process role runner for bounded fixture qualification of external recipes."""
    operations = dict(spec_target['operations'])
    ref_programs = dict(spec_target['reference_programs'])
    skill_text = f"{spec_target['changes']} {spec_target['preserves']}".strip()

    async def _run(role: str, _session_id: str, payload: dict[str, Any], _timeout: float) -> dict[str, Any]:
        if role == 'checker_author':
            faults = []
            for row in payload.get('training', []):
                expected = row.get('expected')
                wrong = (expected + 1) if isinstance(expected, (int, float)) and not isinstance(expected, bool) else '__fault__'
                faults.append({'case': row['id'], 'wrong_output': wrong, 'reason': 'Planted parity divergence check'})
            return {
                'rules': 'Compare canonical JSON output exactly against independently verified expected values.',
                'faults': faults,
            }
        if role == 'actor_author':
            return {
                'skill': skill_text,
                'operations': operations,
                'tools': ref_programs,
            }
        return {'programs': ref_programs}

    return _run


def _resolve_pinned_blob_sha256(local_path: Path, revision: str, rel_file: str) -> str:
    if not local_path.is_dir():
        raise ValueError(f'External repo checkout path does not exist: {local_path}')
    proc = subprocess.run(
        ['git', '-C', str(local_path), 'show', f'{revision}:{rel_file}'],
        capture_output=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode('utf-8', errors='replace').strip()
        raise ValueError(f'Unable to read pinned blob {revision}:{rel_file} from {local_path}: {err}')
    return hashlib.sha256(proc.stdout).hexdigest()


def ingest_external_repo_recipe(
    payload: dict[str, Any],
    *,
    store_home: Path,
    runner: Any = None,
) -> dict[str, Any]:
    """Qualify an external repo/commit/PR recipe via ``cc_factory.run`` and preview the sealed CCv2 package."""
    if not isinstance(payload, dict):
        raise ValueError('Expected a JSON object for external repo ingestion recipe')

    locator = str(payload.get('locator') or '').strip()
    local_path_raw = str(payload.get('local_path') or '').strip()
    revision = str(payload.get('revision') or '').strip()
    rel_file = str(payload.get('file') or '').strip()
    license_name = str(payload.get('license') or 'MIT').strip()
    reuse_approved = payload.get('reuse_approved') is True
    cc_id = str(payload.get('cc_id') or '').strip()
    target = str(payload.get('target') or cc_id).strip()
    version = str(payload.get('version') or '1.0.0').strip()
    symbol = str(payload.get('symbol') or 'entry').strip()
    changes = str(payload.get('changes') or 'External repository optimization capability').strip()
    preserves = str(payload.get('preserves') or 'Preserve greedy parity and output invariants').strip()
    stock_fixture = str(payload.get('stock_fixture') or 'JSON object input mapped to deterministic integer output.').strip()
    operations = payload.get('operations')
    reference_programs = payload.get('reference_programs')
    training = payload.get('training')
    held_out = payload.get('held_out')
    profile_bindings = payload.get('profile_bindings') or ['bluezone-sm89']

    if not locator or not local_path_raw or not revision or not rel_file or not cc_id:
        raise ValueError('locator, local_path, revision, file, and cc_id are required')
    if not reuse_approved:
        raise ValueError('Source reuse_approved must be true before running qualification')
    if not isinstance(operations, dict) or not operations:
        raise ValueError('operations must be a non-empty mapping of operation name -> description')
    if not isinstance(reference_programs, dict) or set(reference_programs) != set(operations):
        raise ValueError('reference_programs must match operations keys')
    if not isinstance(training, list) or not training or not isinstance(held_out, list) or not held_out:
        raise ValueError('Both training and held_out fixture cases are required for parity qualification')

    local_path = Path(local_path_raw)
    sha256 = str(payload.get('sha256') or '').strip()
    if not sha256:
        sha256 = _resolve_pinned_blob_sha256(local_path, revision, rel_file)

    source_spec: dict[str, Any] = {
        'kind': 'repository',
        'locator': locator,
        'local_path': str(local_path),
        'revision': revision,
        'license': license_name,
        'reuse_approved': True,
        'file': rel_file,
        'sha256': sha256,
    }
    if isinstance(payload.get('excerpt'), dict):
        source_spec['excerpt'] = payload['excerpt']

    target_spec: dict[str, Any] = {
        'target': target,
        'cc': cc_id,
        'scope': 'mapped',
        'version': version,
        'symbol': symbol,
        'changes': changes,
        'preserves': preserves,
        'stock_fixture': stock_fixture,
        'operations': operations,
        'reference_programs': reference_programs,
        'training': training,
        'held_out': held_out,
    }
    intake = {'source': source_spec, 'targets': [target_spec]}

    store_home.mkdir(parents=True, exist_ok=True)
    task_id = f"ccingest-{uuid.uuid4().hex[:12]}"
    selected_runner = runner or _deterministic_recipe_runner(target_spec)

    with Store(store_home) as store:
        store.create_task({
            'task_id': task_id,
            'objective': f'Ingest and qualify external repo CC {cc_id} from {locator}@{revision[:12]}',
            'constraints': {'cc_factory': {'component_map': [target], 'max_seconds': 60}},
            'allowed_effects': ['process.exec'],
        })
        result = cc_factory.run(store, task_id, intake, runner=selected_runner)
        cand = (result.get('candidates') or [{}])[0]
        release = cand.get('release')
        qual_id = cand.get('qualification_id')

        manifest_preview: dict[str, Any] | None = None
        bundle_files: list[str] = []
        parity_summary = {
            'verdict': 'rejected',
            'training_passed': 0,
            'training_total': len(training),
            'held_out_passed': 0,
            'held_out_total': len(held_out),
            'fault_controls_passed': 0,
            'fault_controls_total': 0,
        }
        if qual_id:
            qual_rec = store.read(task_id, qual_id)['values']
            checks = qual_rec.get('checks') or []
            parity_summary = {
                'verdict': qual_rec.get('verdict'),
                'training_passed': sum(1 for c in checks if c.get('suite') == 'training' and c.get('passed') is True),
                'training_total': sum(1 for c in checks if c.get('suite') == 'training'),
                'held_out_passed': sum(1 for c in checks if c.get('suite') == 'held_out' and c.get('passed') is True),
                'held_out_total': sum(1 for c in checks if c.get('suite') == 'held_out'),
                'fault_controls_passed': sum(1 for c in checks if c.get('suite') in {'planted_fault', 'behavioral_mutant'} and c.get('passed') is True),
                'fault_controls_total': sum(1 for c in checks if c.get('suite') in {'planted_fault', 'behavioral_mutant'}),
            }
        if release:
            manifest_preview, bundle_path = Host(store.home / 'ccstore').release(release)
            bundle_files = sorted(p.name for p in bundle_path.iterdir() if p.is_file())

    receipt_id = f"ccqual-{uuid.uuid4().hex[:12]}"
    preview = {
        'schema': SCHEMA_INGEST,
        'ok': result.get('outcome') == 'experimental_admitted',
        'receipt_id': receipt_id,
        'job_id': result.get('job_id'),
        'task_id': task_id,
        'outcome': result.get('outcome'),
        'cc_id': cc_id,
        'target': target,
        'version': version,
        'profile_bindings': [str(b) for b in profile_bindings if isinstance(b, str) and b.strip()],
        'changes': changes,
        'operations': operations,
        'sealed_sha256': release or '',
        'qualification_id': qual_id,
        'qualification_verdict': parity_summary.get('verdict'),
        'parity_summary': parity_summary,
        'source_provenance': cand.get('source') or {
            'kind': 'repository',
            'locator': locator,
            'revision': revision,
            'license': license_name,
            'file': rel_file,
            'sha256': sha256,
        },
        'manifest': manifest_preview,
        'bundle_files': bundle_files,
        'reasons': cand.get('reasons') or [],
        'preview_only': True,
        'recorded_at': _iso_utc(),
    }

    receipts_dir = store_home / 'cc_factory_receipts'
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f'{receipt_id}.json').write_text(
        json.dumps(preview, indent=2, sort_keys=True),
        encoding='utf-8',
    )
    return preview
