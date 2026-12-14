"""Effective default Factory CC roster and catalog pruning helpers.

Keeps Scheduler / Planner catalog exposure focused on the active generalist defaults
and MiMo specialist CCs, pruning excluded Builder, Lab, generic, and methodology CCs
from default delivery flows.
"""
from __future__ import annotations

import copy
from functools import lru_cache
import json
from pathlib import Path

ROSTER_PATH = Path(__file__).with_name('ccs') / 'mimo_active_roster.json'
DEFAULT_PROFILE = 'mimo_spark'


@lru_cache(maxsize=4)
def _load_document(path: str = str(ROSTER_PATH)) -> dict:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load_roster(profile: str = DEFAULT_PROFILE) -> dict:
    """Return a copy of the active CC roster profile."""
    doc = _load_document()
    profiles = doc.get('profiles') or {}
    if profile not in profiles:
        supported = ', '.join(sorted(profiles))
        raise KeyError(f'Unknown CC roster profile {profile!r}; available: [{supported}]')
    return copy.deepcopy(profiles[profile])


def _canonical_id(cc_id: str, roster: dict) -> str:
    aliases = roster.get('specialist_aliases') or {}
    return str(aliases.get(cc_id, cc_id))


def is_default_allowed(cc_id: str, profile: str = DEFAULT_PROFILE, *, include_specialists: bool = True) -> bool:
    """True when ``cc_id`` is admitted in the default delivery roster for ``profile``."""
    if not isinstance(cc_id, str) or not cc_id:
        return False
    roster = load_roster(profile)
    excluded = set(roster.get('excluded_from_default_delivery') or [])
    prefixes = tuple(roster.get('excluded_prefixes') or [])
    canonical = _canonical_id(cc_id, roster)
    if cc_id in excluded or canonical in excluded:
        return False
    if any(cc_id.startswith(pref) or canonical.startswith(pref) for pref in prefixes):
        return False
    allowed = set(roster.get('generalist_defaults') or [])
    if include_specialists:
        allowed |= set(roster.get('mimo_specialists') or [])
    return cc_id in allowed or canonical in allowed


def _entry_cc_id(item) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ('id', 'cc', 'capsule_id'):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
    return ''


def filter_catalog(catalog, profile: str = DEFAULT_PROFILE, include_specialists: bool = True):
    """Prune a CC catalog (dict, wrapper ``{'capsules': ...}``, or list) to the active roster."""
    if isinstance(catalog, dict):
        if 'capsules' in catalog and isinstance(catalog['capsules'], (dict, list)):
            out = dict(catalog)
            out['capsules'] = filter_catalog(
                catalog['capsules'],
                profile=profile,
                include_specialists=include_specialists,
            )
            return out
        return {
            key: value
            for key, value in catalog.items()
            if is_default_allowed(
                _entry_cc_id(value) or str(key),
                profile=profile,
                include_specialists=include_specialists,
            )
        }
    if isinstance(catalog, (list, tuple)):
        filtered = [
            item
            for item in catalog
            if is_default_allowed(
                _entry_cc_id(item),
                profile=profile,
                include_specialists=include_specialists,
            )
        ]
        return type(catalog)(filtered) if isinstance(catalog, tuple) else filtered
    raise TypeError(f'Unsupported catalog container type: {type(catalog).__name__}')


def default_ccs_for_kind(kind: str, profile: str = DEFAULT_PROFILE) -> list[str]:
    """Return the default ordered CC IDs for a task-graph node kind."""
    roster = load_roster(profile)
    by_kind = roster.get('defaults_by_kind') or {}
    key = str(kind or '').strip().lower()
    if key in by_kind:
        return list(by_kind[key])
    return list(roster.get('generalist_defaults') or [])


def list_profiles() -> list[str]:
    """Return sorted profile names registered in ``mimo_active_roster.json``."""
    doc = _load_document()
    return sorted((doc.get('profiles') or {}).keys())


def profile_cc_ids(profile: str = DEFAULT_PROFILE, *, include_specialists: bool = True) -> list[str]:
    """Return the deduplicated, sorted list of CC ids admitted by ``profile``."""
    roster = load_roster(profile)
    ids = set(roster.get('generalist_defaults') or [])
    if include_specialists:
        ids |= set(roster.get('mimo_specialists') or [])
    return sorted(ids)
