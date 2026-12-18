"""Host-side composition and bounded experiments for sealed engine slot patches."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from functools import lru_cache
import hashlib
from heapq import heapify, heappop, heappush, heapreplace
from itertools import islice, product
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
from typing import Literal

from . import perf_predictor, post_cartesian_predictor, tactics_ledger as ledger, targets
from .redact import sanitize
from .release import digest_of


EXPERT_OFFLOAD = 'expert_offload'
SCREENING_CONTEXT_FIELDS = ('base_commit', 'pack_manifest_sha256', 'target_profile')
_DEFAULT_SELECT_DIVERSE = post_cartesian_predictor.select_diverse


def _select_diverse_fast(
    ranked: Sequence[VariantCombo],
    groups: Mapping[str, tuple[str, ...]],
    budget: int,
    *,
    _canonical_layout: bool = False,
) -> list[VariantCombo]:
    """Exact O(N + B log N) two-level bucketed lazy-heap equivalent of post_cartesian_predictor.select_diverse.

    Maintains identical lexicographical key:
      (uses[compute], rank + sum(uses[k] for k in keys if k != compute), rank)
    exploiting monotonicity of uses[k] (non-decreasing +1 per selection).
    """
    n = len(ranked)
    if budget <= 0 or n == 0:
        return []
    if budget >= n or not groups:
        return list(ranked[:budget])

    group_items = list(groups.items())
    has_compute = group_items[0][0] == 'C'
    compute_names = group_items[0][1] if has_compute else ()
    sec_group_names = [names for _, names in (group_items[1:] if has_compute else group_items)]
    n_sec_dims = len(sec_group_names)

    # Map slot names -> positional index in selections when all combos share canonical slot order.
    first_sel = ranked[0].selections
    slot_pos = {slot.name: idx for idx, (slot, _) in enumerate(first_sel)}
    if _canonical_layout:
        same_layout = True
    else:
        canonical_slots = tuple([slot.name for slot, _ in first_sel])
        n_canon = len(canonical_slots)
        same_layout = True
        for c in ranked:
            s = c.selections
            if len(s) != n_canon:
                same_layout = False
                break
            for i in range(n_canon):
                if s[i][0].name != canonical_slots[i]:
                    same_layout = False
                    break
            if not same_layout:
                break

    c_id_map: dict[tuple[str, ...], int] = {}
    sub_heaps: list[list[tuple[int, int]]] = []
    sec_maps: list[dict[tuple[str, ...], int]] = [{} for _ in range(n_sec_dims)]
    next_sec_id = 0

    if same_layout:
        c_idx = tuple(slot_pos[name] for name in compute_names)
        c_single = c_idx[0] if len(c_idx) == 1 else -1
        sec_idxs = [tuple(slot_pos[name] for name in names) for names in sec_group_names]
        sec_singles = [idxs[0] if len(idxs) == 1 else -1 for idxs in sec_idxs]
    else:
        c_idx = ()
        c_single = -1
        sec_idxs = []
        sec_singles = []

    if n_sec_dims == 0:
        sec_s0: list[int] = []
        sec_s1: list[int] = []
        sec_tuples: list[tuple[int, ...]] = []
    elif n_sec_dims == 1:
        sec_s0 = [0] * n
        sec_s1 = []
        sec_tuples = []
    elif n_sec_dims == 2:
        sec_s0 = [0] * n
        sec_s1 = [0] * n
        sec_tuples = []
    else:
        sec_s0 = []
        sec_s1 = []
        sec_tuples = [()] * n

    if not has_compute:
        sub_heaps.append([])

    for rank, combo in enumerate(ranked):
        if same_layout:
            sel = combo.selections
            if has_compute:
                c_val = sel[c_single][1].name if c_single >= 0 else tuple(sel[i][1].name for i in c_idx)
                cid = c_id_map.get(c_val)  # type: ignore[arg-type]
                if cid is None:
                    cid = len(sub_heaps)
                    c_id_map[c_val] = cid  # type: ignore[index]
                    sub_heaps.append([])
            else:
                cid = 0
            sub_heaps[cid].append((rank, rank))
            if n_sec_dims == 1:
                si = sec_singles[0]
                sv = sel[si][1].name if si >= 0 else tuple(sel[i][1].name for i in sec_idxs[0])
                smap = sec_maps[0]
                sid = smap.get(sv)  # type: ignore[arg-type]
                if sid is None:
                    sid = next_sec_id
                    next_sec_id += 1
                    smap[sv] = sid  # type: ignore[index]
                sec_s0[rank] = sid
            elif n_sec_dims == 2:
                si0, si1 = sec_singles[0], sec_singles[1]
                sv0 = sel[si0][1].name if si0 >= 0 else tuple(sel[i][1].name for i in sec_idxs[0])
                smap0 = sec_maps[0]
                sid0 = smap0.get(sv0)  # type: ignore[arg-type]
                if sid0 is None:
                    sid0 = next_sec_id
                    next_sec_id += 1
                    smap0[sv0] = sid0  # type: ignore[index]
                sec_s0[rank] = sid0
                sv1 = sel[si1][1].name if si1 >= 0 else tuple(sel[i][1].name for i in sec_idxs[1])
                smap1 = sec_maps[1]
                sid1 = smap1.get(sv1)  # type: ignore[arg-type]
                if sid1 is None:
                    sid1 = next_sec_id
                    next_sec_id += 1
                    smap1[sv1] = sid1  # type: ignore[index]
                sec_s1[rank] = sid1
            elif n_sec_dims > 2:
                row = []
                for d_i in range(n_sec_dims):
                    si = sec_singles[d_i]
                    sv = sel[si][1].name if si >= 0 else tuple(sel[i][1].name for i in sec_idxs[d_i])
                    smap = sec_maps[d_i]
                    sid = smap.get(sv)  # type: ignore[arg-type]
                    if sid is None:
                        sid = next_sec_id
                        next_sec_id += 1
                        smap[sv] = sid  # type: ignore[index]
                    row.append(sid)
                sec_tuples[rank] = tuple(row)
        else:
            choices = combo.choices
            if has_compute:
                c_val_t = tuple(choices[name] for name in compute_names)
                cid = c_id_map.get(c_val_t)
                if cid is None:
                    cid = len(sub_heaps)
                    c_id_map[c_val_t] = cid
                    sub_heaps.append([])
            else:
                cid = 0
            sub_heaps[cid].append((rank, rank))
            if n_sec_dims == 1:
                sv_t = tuple(choices[name] for name in sec_group_names[0])
                smap = sec_maps[0]
                sid = smap.get(sv_t)
                if sid is None:
                    sid = next_sec_id
                    next_sec_id += 1
                    smap[sv_t] = sid
                sec_s0[rank] = sid
            elif n_sec_dims == 2:
                sv0_t = tuple(choices[name] for name in sec_group_names[0])
                smap0 = sec_maps[0]
                sid0 = smap0.get(sv0_t)
                if sid0 is None:
                    sid0 = next_sec_id
                    next_sec_id += 1
                    smap0[sv0_t] = sid0
                sec_s0[rank] = sid0
                sv1_t = tuple(choices[name] for name in sec_group_names[1])
                smap1 = sec_maps[1]
                sid1 = smap1.get(sv1_t)
                if sid1 is None:
                    sid1 = next_sec_id
                    next_sec_id += 1
                    smap1[sv1_t] = sid1
                sec_s1[rank] = sid1
            elif n_sec_dims > 2:
                row = []
                for d_i, names in enumerate(sec_group_names):
                    sv_t = tuple(choices[name] for name in names)
                    smap = sec_maps[d_i]
                    sid = smap.get(sv_t)
                    if sid is None:
                        sid = next_sec_id
                        next_sec_id += 1
                        smap[sv_t] = sid
                    row.append(sid)
                sec_tuples[rank] = tuple(row)

    # Every sub_heaps[c] was appended in strictly ascending rank order, so it is already a valid min-heap!
    c_uses = [0] * len(sub_heaps)
    sec_uses = [0] * next_sec_id
    outer_heap: list[tuple[int, int, int, int]] = [
        (0, sh[0][0], sh[0][1], cid) for cid, sh in enumerate(sub_heaps) if sh
    ]
    heapify(outer_heap)
    selected: list[VariantCombo] = []

    if n_sec_dims == 0:
        # Pure compute rotation (zero secondary penalty): sub_heaps[c] is FIFO in rank order!
        cursors = [0] * len(sub_heaps)
        for _ in range(budget):
            o_c_use, _, r, cid = heappop(outer_heap)
            selected.append(ranked[r])
            if has_compute:
                c_uses[cid] = o_c_use + 1
            nxt_idx = cursors[cid] + 1
            cursors[cid] = nxt_idx
            sh = sub_heaps[cid]
            if nxt_idx < len(sh):
                nxt_r = sh[nxt_idx][1]
                heappush(outer_heap, (c_uses[cid], nxt_r, nxt_r, cid))
        return selected

    if n_sec_dims == 1:
        for _ in range(budget):
            while True:
                o_c_use, o_sec, o_rank, cid = heappop(outer_heap)
                sh = sub_heaps[cid]
                while True:
                    h_sec, r = sh[0]
                    cur_sec = r + sec_uses[sec_s0[r]]
                    if cur_sec == h_sec:
                        break
                    heapreplace(sh, (cur_sec, r))
                cur_c_use = c_uses[cid]
                if cur_c_use == o_c_use and h_sec == o_sec and r == o_rank:
                    heappop(sh)
                    selected.append(ranked[r])
                    if has_compute:
                        c_uses[cid] = cur_c_use + 1
                    sec_uses[sec_s0[r]] += 1
                    if sh:
                        nxt_sec, nxt_r = sh[0]
                        heappush(outer_heap, (c_uses[cid], nxt_sec, nxt_r, cid))
                    break
                heappush(outer_heap, (cur_c_use, h_sec, r, cid))
        return selected

    if n_sec_dims == 2:
        for _ in range(budget):
            while True:
                o_c_use, o_sec, o_rank, cid = heappop(outer_heap)
                sh = sub_heaps[cid]
                while True:
                    h_sec, r = sh[0]
                    cur_sec = r + sec_uses[sec_s0[r]] + sec_uses[sec_s1[r]]
                    if cur_sec == h_sec:
                        break
                    heapreplace(sh, (cur_sec, r))
                cur_c_use = c_uses[cid]
                if cur_c_use == o_c_use and h_sec == o_sec and r == o_rank:
                    heappop(sh)
                    selected.append(ranked[r])
                    if has_compute:
                        c_uses[cid] = cur_c_use + 1
                    sec_uses[sec_s0[r]] += 1
                    sec_uses[sec_s1[r]] += 1
                    if sh:
                        nxt_sec, nxt_r = sh[0]
                        heappush(outer_heap, (c_uses[cid], nxt_sec, nxt_r, cid))
                    break
                heappush(outer_heap, (cur_c_use, h_sec, r, cid))
        return selected

    for _ in range(budget):
        while True:
            o_c_use, o_sec, o_rank, cid = heappop(outer_heap)
            sh = sub_heaps[cid]
            while True:
                h_sec, r = sh[0]
                sids = sec_tuples[r]
                cur_sec = r + sum(sec_uses[s] for s in sids)
                if cur_sec == h_sec:
                    break
                heapreplace(sh, (cur_sec, r))
            cur_c_use = c_uses[cid]
            if cur_c_use == o_c_use and h_sec == o_sec and r == o_rank:
                heappop(sh)
                selected.append(ranked[r])
                if has_compute:
                    c_uses[cid] = cur_c_use + 1
                for s in sec_tuples[r]:
                    sec_uses[s] += 1
                if sh:
                    nxt_sec, nxt_r = sh[0]
                    heappush(outer_heap, (c_uses[cid], nxt_sec, nxt_r, cid))
                break
            heappush(outer_heap, (cur_c_use, h_sec, r, cid))
    return selected


def _field_conflict_possible(slots: Sequence[SlotSpec], field_name: str) -> bool:
    seen_keys: set[str] = set()
    for slot in slots:
        slot_keys: set[str] = set()
        for opt in slot.options:
            slot_keys.update(getattr(opt, field_name).keys())
        if seen_keys & slot_keys:
            return True
        seen_keys.update(slot_keys)
    return False


def _prediction_conflict_possible(slots: Sequence[SlotSpec]) -> bool:
    seen_inputs: set[str] = set()
    seen_pack: set[str] = set()
    for slot in slots:
        slot_inputs: set[str] = set()
        slot_pack: set[str] = set()
        for opt in slot.options:
            for key, value in opt.prediction_inputs.items():
                if key == 'target_bottleneck':
                    continue
                if key == 'pack':
                    if isinstance(value, Mapping):
                        slot_pack.update(value.keys())
                else:
                    slot_inputs.add(key)
        if (seen_inputs & slot_inputs) or (seen_pack & slot_pack):
            return True
        seen_inputs.update(slot_inputs)
        seen_pack.update(slot_pack)
    return False


def _has_field_conflict(selections: Sequence[tuple[SlotSpec, SlotOption]], field_name: str) -> bool:
    merged: dict = {}
    for _, option in selections:
        flags = getattr(option, field_name)
        if not flags:
            continue
        for key, value in flags.items():
            if key in merged and merged[key] != value:
                return True
            merged[key] = value
    return False


@dataclass(frozen=True)
class SlotOption:
    """A choice carrying a sealed git format-patch, runtime flags, or both.

    Runtime arguments are keyed by switch so contradictory settings can be rejected.
    prediction_inputs supplies optional predict_candidate keyword arguments, including pack.
    """

    name: str
    patch: bytes = b''
    patch_sha256: str | None = None
    env_flags: Mapping[str, str] = field(default_factory=dict)
    launch_flags: Mapping[str, str | None] = field(default_factory=dict)
    prediction_inputs: Mapping = field(default_factory=dict)
    tactic_ids: tuple[str, ...] = ()
    cdr_traits: tuple[str, ...] = ()
    requires_traits: tuple[str, ...] = ()
    conflicts_with_traits: tuple[str, ...] = ()
    gate_policy: str = 'bit_exact'

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name or not isinstance(self.patch, bytes):
            raise ValueError('Slot options require a name and immutable patch bytes')
        if self.name == 'stock' and self.patch:
            raise ValueError('Stock cannot change the source tree')
        if self.gate_policy not in ('bit_exact', 'quality_non_inferiority'):
            raise ValueError(f'Invalid gate_policy for {self.name}')
        for field_name in ('cdr_traits', 'requires_traits', 'conflicts_with_traits'):
            traits = getattr(self, field_name)
            if not isinstance(traits, tuple) or any(not isinstance(trait, str) or not trait for trait in traits):
                raise ValueError(f'Invalid {field_name} for {self.name}')
        if self.patch_sha256 is not None and self.patch_sha256 != hashlib.sha256(self.patch).hexdigest():
            raise ValueError(f'Patch digest mismatch for {self.name}')
        for field_name in ('env_flags', 'launch_flags'):
            flags = getattr(self, field_name)
            if not isinstance(flags, Mapping) or any(
                not isinstance(key, str) or not key or '\0' in key or '=' in key
                or not (isinstance(value, str) and '\0' not in value
                        or field_name == 'launch_flags' and value is None)
                for key, value in flags.items()
            ):
                raise ValueError(f'Invalid {field_name} for {self.name}')


@dataclass(frozen=True)
class SlotSpec:
    """One component and its repo-relative globs. ** matches zero or more path components.

    An empty ownership tuple permits only options without source patches.

    A trusted host merge_hook can handle an overlapping patch that git am cannot apply.
    It receives a clean checkout at the pre-patch commit and the sealed patch bytes.
    It must commit its resolution within this slot's owned paths.
    """

    name: str
    owned_paths: tuple[str, ...]
    options: tuple[SlotOption, ...] = (SlotOption('stock'),)
    merge_hook: Callable[[Path, bytes], None] | None = None
    dimension: str | None = None
    cc_id: str | None = None
    cc_release: str | None = None


@dataclass(frozen=True)
class VariantCombo:
    """A complete selection, including stock options, in canonical slot order."""

    selections: tuple[tuple[SlotSpec, SlotOption], ...]

    @property
    def choices(self) -> dict[str, str]:
        return {slot.name: option.name for slot, option in self.selections}


def _active_traits(combo: VariantCombo) -> set[str]:
    return {trait for _, option in combo.selections if option.name != 'stock' for trait in option.cdr_traits}


def _trait_problems(combo: VariantCombo, future_traits: set[str]) -> list[str]:
    active_traits = _active_traits(combo)
    problems = []
    for slot, option in combo.selections:
        if option.name == 'stock':
            continue
        missing = sorted(set(option.requires_traits) - active_traits - future_traits)
        conflicts = sorted(active_traits.intersection(option.conflicts_with_traits))
        if missing:
            problems.append(f'{slot.name}={option.name} requires missing traits {missing}')
        if conflicts:
            problems.append(f'{slot.name}={option.name} conflicts with active traits {conflicts}')
    return problems


def validate_combo_traits(combo: VariantCombo) -> tuple[bool, list[str]]:
    """Check the requirements and conflicts of the selected non-stock options."""
    problems = _trait_problems(combo, set())
    return not problems, problems


def effective_gate_policy(combo: VariantCombo) -> str:
    """Return the quality gate required by the selected options and their traits."""
    if any(option.name != 'stock' and option.gate_policy == 'quality_non_inferiority'
           for _, option in combo.selections):
        return 'quality_non_inferiority'
    from .lab_quality import requires_quality
    if requires_quality(_active_traits(combo)):
        return 'quality_non_inferiority'
    return 'bit_exact'


@dataclass(frozen=True)
class CompositionResult:
    variant_id: str
    worktree_dir: Path
    base_commit: str
    env_flags: dict[str, str]
    launch_flags: dict[str, str | None]
    choices: dict[str, str]
    commit: str | None = None
    tree: str | None = None
    conflict_receipt: dict | None = None

    @property
    def ok(self) -> bool:
        return self.conflict_receipt is None


DEFAULT_MIMO_SLOTS = (
    SlotSpec('compute_intra', ('ggml/src/ggml-cuda/**', 'ggml/src/ggml-cpu/**')),
    SlotSpec('compute_inter', ('src/llama-graph.*', 'src/llama-model.*', 'src/models/**')),
    SlotSpec('rust_kernel', ('rust/**', 'crates/**'), dimension='C'),
    SlotSpec('residency_data', ('src/llama-context.*', 'src/llama-moe-cache.*',
                                'src/llama-kv-cache*', 'src/llama-memory*'), dimension='D'),
    SlotSpec('serving_spec', ('tools/server/**', 'src/llama-batch.*', 'common/speculative.*'), dimension='R'),
)

DEFAULT_GRANITE_HYBRID_SLOTS = (
    SlotSpec('compute_intra', ('ggml/src/ggml-cpu/arch/x86/quants.c', 'ggml/src/ggml-cpu/vec.cpp')),
    SlotSpec('rust_kernel', ('rust/bluezone_granite_kernels/**', 'ggml/src/ggml-cpu/CMakeLists.txt',
                             'ggml/src/ggml-cpu/ops.cpp'), dimension='C'),
    SlotSpec('compute_inter', ('src/models/granite-hybrid.cpp', 'src/models/mamba-base.cpp',
                               'src/llama-graph.cpp')),
    SlotSpec('residency_data', ('src/llama-memory-hybrid.cpp', 'src/llama-memory-recurrent.cpp',
                                'src/llama-context.cpp'), dimension='D'),
    SlotSpec('serving_spec', ('tools/server/**', 'common/speculative.*'), dimension='R'),
)

DEFAULT_GRANITE_GPU_SLOTS = (
    SlotSpec('C_cuda_quant', ('ggml/src/ggml-cuda/hooks/cuda_mmvq_*.cuh',), cc_id='backend.build_quantized_matmul_kernel'),
    SlotSpec('C_cuda_ssm', ('ggml/src/ggml-cuda/hooks/cuda_ssm_*.cuh',), cc_id='backend.build_mamba_block_fuser'),
    SlotSpec('C_graph_fuse', ('src/models/hooks/granite_*.inc',), cc_id='backend.build_moe_block_fuser'),
    SlotSpec('D_hybrid_mem', ('src/hooks/hybrid_*.inc',)),
    SlotSpec('D_pack', ()),
    SlotSpec('R_spec', ()),
    SlotSpec('R_gpu_runtime', (), cc_id='backend.build_cuda_graph_pipeline'),
)


@dataclass(frozen=True)
class StackedMatrixSpec:
    """A Gen-2+ matrix rebased onto a Lab-selected winning candidate commit."""

    base_commit: str
    parent_choices: Mapping[str, str]
    slots: tuple[SlotSpec, ...]


def _intersect(left, right, repeat, compatible):
    """Test two glob languages by visiting pairs of pattern positions."""
    pending = [(0, 0, False)]
    seen = set()
    while pending:
        i, j, used = state = pending.pop()
        if state in seen:
            continue
        seen.add(state)
        if i == len(left) and j == len(right) and used:
            return True
        a = left[i] if i < len(left) else None
        b = right[j] if j < len(right) else None
        if a == repeat:
            pending.append((i + 1, j, used))
        if b == repeat:
            pending.append((i, j + 1, used))
        if a is not None and b is not None and compatible(a, b):
            pending.append((i + (a != repeat), j + (b != repeat), True))
    return False


@lru_cache(maxsize=2048)
def _component_overlap(left, right):
    # A class/range only changes membership at its literal characters or range
    # endpoints. Test those points and their neighbors, including non-ASCII.
    points = {1, 46, 48}
    for char in left + right:
        points.update(range(max(1, ord(char) - 1), min(0x10ffff, ord(char) + 1) + 1))
    alphabet = {chr(point) for point in points if point != ord('/')}
    a, b = _glob_tokens(left), _glob_tokens(right)
    return _intersect(a, b, '*', lambda x, y: any(
        fnmatchcase(char, x) and fnmatchcase(char, y) for char in alphabet))


def _glob_tokens(pattern):
    tokens = []
    i = 0
    while i < len(pattern):
        start = i
        i += 1
        if pattern[start] == '[':
            cursor = i + (pattern[i:i + 1] == '!')
            cursor += pattern[cursor:cursor + 1] == ']'
            end = pattern.find(']', cursor)
            if end != -1:
                i = end + 1
        tokens.append(pattern[start:i])
    return tokens


def _paths_overlap(left, right):
    return _intersect(left.split('/'), right.split('/'), '**', _component_overlap)


def validate_slot_disjointness(slots: Sequence[SlotSpec]) -> None:
    """Raise ValueError on an ambiguous declaration before any paths are touched."""
    ordered = sorted(slots, key=lambda slot: slot.name)
    names = [slot.name for slot in ordered]
    if len(names) != len(set(names)) or not all(names):
        raise ValueError('Slot names must be nonempty and unique')
    seen = []
    for slot in ordered:
        options = [option.name for option in slot.options]
        if 'stock' not in options or len(options) != len(set(options)):
            raise ValueError(f'{slot.name} requires unique options including stock')
        if slot.merge_hook is not None and not callable(slot.merge_hook):
            raise ValueError(f'{slot.name} merge hook must be callable')
        if not slot.owned_paths and (slot.merge_hook is not None or any(option.patch for option in slot.options)):
            raise ValueError(f'{slot.name} requires owned_paths for source patches or a merge hook')
        if any(
            '\0' in glob or any(part in {'', '.', '..'} for part in glob.split('/'))
            for glob in slot.owned_paths
        ):
            raise ValueError(f'{slot.name} requires repo-relative owned_paths globs')
        for other in seen:
            if slot.merge_hook is not None or other.merge_hook is not None:
                continue
            for a in sorted(other.owned_paths):
                for b in sorted(slot.owned_paths):
                    if _paths_overlap(a, b):
                        raise ValueError(f'Slots {other.name} ({a}) and {slot.name} ({b}) overlap')
        seen.append(slot)


def _merge_fields(selections, field_name):
    merged = {}
    for slot, option in selections:
        for key, value in getattr(option, field_name).items():
            if key in merged and merged[key] != value:
                raise ValueError(f'{field_name} conflict for {key} at {slot.name}/{option.name}')
            merged[key] = value
    return dict(sorted(merged.items()))


def _git(repo, *args, data=None, check=True):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
         '-c', 'commit.gpgSign=false', '-c', 'am.threeWay=false',
         '-c', 'core.fsmonitor=false', '-c', 'rerere.enabled=false', '-c', 'user.name=Factory Matrix',
         '-c', 'user.email=factory-matrix@localhost', *args],
        input=data, env=env, capture_output=True, check=check, timeout=120,
    )


def _rev(repo, expression):
    return _git(repo, 'rev-parse', '--verify', '--end-of-options', expression).stdout.decode().strip()


def _changed_paths(repo, start, end):
    """Inspect every commit, including paths that a later mail in the series reverted."""
    commits = _git(repo, 'rev-list', f'{start}..{end}').stdout.splitlines()
    changed = set()
    for commit in commits:
        paths = _git(repo, 'diff-tree', '-m', '-r', '--no-commit-id', '--name-only',
                     '--no-renames', '-z', commit.decode()).stdout
        changed.update(path.decode(errors='surrogateescape') for path in paths.split(b'\0') if path)
    return sorted(changed)


def compose_variant_tree(base_repo, base_ref, combo: VariantCombo, worktree_dir) -> CompositionResult:
    """Apply an ordered mail series per slot to a fresh detached worktree.

    A failed composition removes only the worktree it created and returns the
    failed stage and slot. Callers own successful worktrees through build intake.
    """
    selections = sorted(combo.selections, key=lambda item: item[0].name)
    validate_slot_disjointness([slot for slot, _ in selections])
    for slot, option in selections:
        if option not in slot.options:
            raise ValueError(f'{option.name} is not declared by {slot.name}')
    path = Path(worktree_dir).absolute()
    base = _rev(base_repo, f'{base_ref}^{{commit}}')
    identity = [(slot.name, option.name, hashlib.sha256(option.patch).hexdigest(),
                 dict(option.env_flags), dict(option.launch_flags))
                for slot, option in selections]
    env, launch = {}, {}
    created = False
    slot_name = option_name = None
    stage = 'flags'
    paths = []

    def result(*, commit=None, tree=None, conflict=None):
        payload = json.dumps([base, identity, env, launch, tree], sort_keys=True).encode()
        variant_id = 'variant-' + hashlib.sha256(payload).hexdigest()
        return CompositionResult(variant_id, path, base, env, launch, combo.choices, commit, tree, conflict)

    try:
        env = _merge_fields(selections, 'env_flags')
        launch = _merge_fields(selections, 'launch_flags')
        stage = 'worktree'
        if path.exists() or path.is_symlink():
            raise ValueError('Composition requires an unused worktree path')
        _git(base_repo, 'worktree', 'add', '--detach', '--', str(path), base)
        created = True
        for slot, option in selections:
            slot_name, option_name = slot.name, option.name
            stage = 'apply'
            paths = []
            if option.name == 'stock':
                continue
            if not option.patch:
                if not (option.env_flags or option.launch_flags):
                    raise ValueError('Non-stock option requires a sealed patch or runtime flags')
                continue
            before = _rev(path, 'HEAD')
            applied = _git(path, 'am', '--no-3way', '--no-utf8', '--committer-date-is-author-date',
                           data=option.patch, check=False)
            if applied.returncode:
                hook = slot.merge_hook or next(
                    (earlier.merge_hook for earlier, choice in selections if earlier.name < slot.name
                     and choice.patch and earlier.merge_hook is not None
                     and any(_paths_overlap(a, b) for a in earlier.owned_paths for b in slot.owned_paths)),
                    None,
                )
                if hook is None:
                    raise ValueError(applied.stderr.decode(errors='replace').strip() or 'git am rejected the patch')
                _git(path, 'am', '--abort')
                stage = 'merge_hook'
                try:
                    hook(path, option.patch)
                except Exception as exc:
                    raise ValueError(f'Merge hook failed: {exc}') from exc
            after = _rev(path, 'HEAD')
            if (after == before or _git(path, 'merge-base', '--is-ancestor', before, after, check=False).returncode
                    or _git(path, 'status', '--porcelain', '--untracked-files=all').stdout):
                raise ValueError('Patch resolution must leave clean committed descendants')
            stage = 'ownership'
            paths = [name for name in _changed_paths(path, before, after)
                     if not any(_path_matches(glob, name) for glob in slot.owned_paths)]
            if paths:
                raise ValueError('Patch touches paths outside the slot ownership')
        return result(commit=_rev(path, 'HEAD'), tree=_rev(path, 'HEAD^{tree}'))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        conflict = dict(stage=stage, slot=slot_name, option=option_name,
                        reason=sanitize(str(exc))[:1000], paths=paths)
        if created:
            try:
                _git(base_repo, 'worktree', 'remove', '--force', '--', str(path))
            except (OSError, subprocess.SubprocessError):
                conflict['cleanup_failed'] = True
        return result(conflict=conflict)


def _path_matches(glob, name):
    # Mark literal path components so a filename of "**" is still literal.
    return _intersect(glob.split('/'), [(part,) for part in name.split('/')], '**',
                      lambda pattern, part: fnmatchcase(part[0], pattern))


def _prediction_inputs(combo):
    inputs = {}
    pack = {}
    for _, option in combo.selections:
        for key, value in option.prediction_inputs.items():
            if key == 'target_bottleneck':
                continue  # Option intent is used by the wave ranker, never the roofline.
            target, updates = (pack, value) if key == 'pack' else (inputs, {key: value})
            for field_name, setting in updates.items():
                if field_name in target and target[field_name] != setting:
                    return None
                target[field_name] = setting
    return dict(inputs, pack=pack)


def _admissible_inputs(combo, rules, future_traits=None):
    traits_ok = (validate_combo_traits(combo)[0] if future_traits is None
                 else not _trait_problems(combo, future_traits))
    if not traits_ok:
        return None
    try:
        _merge_fields(combo.selections, 'env_flags')
        _merge_fields(combo.selections, 'launch_flags')
    except ValueError:
        return None
    inputs = _prediction_inputs(combo)
    if inputs is None:
        return None
    links = {tactic for _, option in combo.selections for tactic in option.tactic_ids}
    if ledger.matrix_blocked(rules, combo.choices, inputs['pack'].get('id'), links):
        return None
    return inputs


def _score(row):
    """Only verified, positive effects are eligible for interactions."""
    gain = row.get('decode_gain_pct')
    if (all(row.get(gate) is True for gate in ('parity_passed', 'ttft_passed', 'memory_passed'))
            and type(gain) in (float, int) and math.isfinite(gain) and gain > 0):
        return gain
    return 0


def _kernel_priority(profile, bindings, *, allow_fallback=True):
    from .profile_measurements import target_scores
    from .profile_bindings import matching_share, operator_shares

    shares = operator_shares(profile)
    declarative = {key: matching_share(binding, profile, shares) / 100
                   for key, binding in (bindings or {}).items() if binding is not None}
    scores = target_scores(profile["top_kernels"], profile["bottleneck_class"])
    for index, binding in enumerate(profile["recommended_cc_targets"]):
        cc, slot = binding["cc_id"], binding["slot"]
        scores[(cc, slot)] += 0.25 / (index + 1)

    def key(combo):
        matches = []
        for slot, option in combo.selections:
            if option.name == "stock":
                continue
            identity = (slot.cc_id, slot.cc_release) if slot.cc_release else slot.cc_id
            if slot.cc_release and identity not in bindings:
                continue
            if identity in declarative:
                matches.append(declarative[identity])
                continue
            if not allow_fallback:
                continue
            name = re.sub(r"^[cdr][:_.-]", "", slot.name.lower()).replace("-", "_")
            for cc, target in scores:
                if name == target or cc in (slot.cc_id, slot.name, option.name):
                    matches.append(scores[cc, target])
        return max(matches, default=0.)

    return key
def _is_expert_offload(slot_name, option_name):
    return option_name != 'stock' and EXPERT_OFFLOAD in (slot_name, option_name)


def screening_option_sha256(slot, option):
    """Identify the sealed option and its slot for reuse of a measured rejection."""
    return digest_of(dict(
        slot=slot.name, owned_paths=sorted(slot.owned_paths), option=option.name,
        patch_sha256=hashlib.sha256(option.patch).hexdigest(), env_flags=dict(option.env_flags),
        launch_flags=dict(option.launch_flags), prediction_inputs=dict(option.prediction_inputs),
        tactic_ids=option.tactic_ids, cdr_traits=option.cdr_traits, requires_traits=option.requires_traits,
        conflicts_with_traits=option.conflicts_with_traits, gate_policy=option.gate_policy,
    ))


def _screened_out_choices(screened_out, screening_context):
    if screened_out is None:
        return set()
    if not isinstance(screened_out, (list, tuple)):
        raise ValueError('screened_out must be a list of screening receipt rows')
    choices = set()
    for row in screened_out:
        if not isinstance(row, Mapping) or any(
            not isinstance(row.get(key), str) or not row[key].strip() for key in ('slot', 'option', 'reason')
        ) or row['option'] == 'stock':
            raise ValueError('screened_out rows require a slot, a non-stock option and a reason')
        if (isinstance(screening_context, Mapping)
                and all(isinstance(row.get(key), str) and row[key] and row[key] == screening_context.get(key)
                        for key in SCREENING_CONTEXT_FIELDS)
                and isinstance(row.get('option_sha256'), str)):
            choices.add((row['slot'], row['option'], row['option_sha256']))
    return choices


def _eligible_slots(slots, model_fully_resident, *, dimensional=False, screened_out=None, screening_context=None):
    if model_fully_resident is not None and type(model_fully_resident) is not bool:
        raise ValueError('model_fully_resident must be a boolean when supplied')
    excluded = _screened_out_choices(screened_out, screening_context)
    if not model_fully_resident and not excluded:
        return slots

    eligible = []
    for slot in slots:
        options = tuple(option for option in slot.options
                        if not (excluded and (slot.name, option.name, screening_option_sha256(slot, option)) in excluded)
                        and not (model_fully_resident and _is_expert_offload(slot.name, option.name)))
        if len(options) != len(slot.options):
            # An excluded option may have supplied the slot's only dimension trait.
            dimension = _slot_dimension(slot) if dimensional else slot.dimension
            slot = replace(slot, options=options, dimension=dimension)
        eligible.append(slot)
    return eligible


def plan_exploration_batch(
    slots: Sequence[SlotSpec], *, tactics_store=None,
    measured_main_effects: Mapping[tuple[str, str], Mapping] | None = None,
    max_combos: int = 16, phase: str = 'auto', kernel_profile=None, kernel_profile_path=None, profile_bindings=None,
    model_fully_resident: bool | None = None, screened_out=None,
    screening_context=None,
) -> list[VariantCombo]:
    """Return stock/ablations first, then a bounded, order-stratified interaction batch.

    Stage 1 includes every admissible single option. max_combos caps Stage 2.
    Stage 2 expects rows keyed by (slot name, option name) with decode_gain_pct
    and explicit parity_passed, ttft_passed and memory_passed gate results.
    Supply model_fully_resident only for the declared pack on the execution target.
    """
    profile = None
    if kernel_profile is not None or kernel_profile_path is not None:
        from .profile_measurements import load_profile
        profile = load_profile(kernel_profile, path=kernel_profile_path)
    if profile:
        from .profile_bindings import release_bindings

        profile_bindings = release_bindings(slots, store=tactics_store, legacy=profile_bindings)
    priority = _kernel_priority(profile, profile_bindings) if profile else None
    if phase not in {'auto', 'main_effects', 'interactions'}:
        raise ValueError('phase must be auto, main_effects or interactions')
    if type(max_combos) is not int or max_combos < 0:
        raise ValueError('max_combos must be a nonnegative integer')
    validate_slot_disjointness(slots)
    slots = sorted(_eligible_slots(slots, model_fully_resident, screened_out=screened_out,
                                  screening_context=screening_context),
                   key=lambda slot: slot.name)
    effects = measured_main_effects or {}
    stock = {slot.name: next(option for option in slot.options if option.name == 'stock') for slot in slots}

    def combination(changes):
        return VariantCombo(tuple((slot, changes.get(slot.name, stock[slot.name])) for slot in slots))

    baseline = combination({})
    calibration = perf_predictor.latest_calibration(tactics_store)
    base_inputs = _prediction_inputs(baseline)
    if base_inputs is None:
        raise ValueError('Conflicting stock predictor inputs')
    base_prediction = perf_predictor.predict_candidate(calibration=calibration, **base_inputs)
    tactics = ledger.matrix_negative_rules(tactics_store)

    def admissible(combo, future_traits=None):
        inputs = _admissible_inputs(combo, tactics, future_traits)
        if inputs is None:
            return False
        prediction = perf_predictor.predict_candidate(calibration=calibration, **inputs)
        if not prediction['fits_ram']:
            return False
        speed, ttft = prediction['predicted_decode_tok_s'], prediction['predicted_ttft_s']
        base_speed, base_ttft = base_prediction['predicted_decode_tok_s'], base_prediction['predicted_ttft_s']
        return not (base_prediction['fits_ram'] and speed <= base_speed and ttft >= base_ttft
                    and (speed < base_speed or ttft > base_ttft))

    if phase == 'main_effects' or (phase == 'auto' and not effects):
        batch = [baseline]  # always retain the control, even when prediction cannot explain it
        for slot in slots:
            for option in sorted(slot.options, key=lambda option: option.name):
                if option.name != 'stock' and admissible(combo := combination({slot.name: option})):
                    batch.append(combo)
        if priority:
            batch[1:] = sorted(batch[1:], key=priority, reverse=True)
        return batch
    if not max_combos:
        return []

    # Retain a bounded beam for each interaction order as slots are added.
    # Memory and screening scale polynomially with slot count and batch size.
    winners_by_slot = {}
    for slot in slots:
        winners = [(_score(effects.get((slot.name, option.name), {})), option)
                   for option in slot.options if option.name != 'stock']
        winners_by_slot[slot.name] = sorted((item for item in winners if item[0] > 0),
                                           key=lambda item: (-item[0], item[1].name))[:max_combos]
    # A partial selection can still satisfy a requirement with a later slot.
    future_traits = set()
    traits_after_slot = {}
    for slot in reversed(slots):
        traits_after_slot[slot.name] = future_traits.copy()
        future_traits.update(trait for _, option in winners_by_slot[slot.name] for trait in option.cdr_traits)

    beam = {0: [(0, {})]}
    for slot in slots:
        future_traits = traits_after_slot[slot.name]
        expanded = defaultdict(list)
        for order, states in beam.items():
            for score, changes in states:
                if not _trait_problems(combination(changes), future_traits):
                    expanded[order].append((score, changes))
                for gain, option in winners_by_slot[slot.name]:
                    selected = {**changes, slot.name: option}
                    if admissible(combination(selected), future_traits):
                        expanded[order + 1].append((score + gain, selected))
        beam = {order: sorted(states, key=lambda item: (
            -priority(combination(item[1])) if priority else 0,
            -item[0], tuple((name, option.name) for name, option in item[1].items())
        ))[:max_combos] for order, states in expanded.items()}

    # Allocate early Lab slots to a stack and to low-order interactions before
    # filling the remaining budget with alternatives at each order.
    orders = sorted(order for order in beam if order >= 2)
    if not orders:
        return []
    priority = [orders[-1], *orders[:-1]]
    batch = []
    for rank in range(max_combos):
        for order in priority:
            if rank < len(beam[order]):
                batch.append(combination(beam[order][rank][1]))
                if len(batch) == max_combos:
                    return batch
    return batch


MAX_DELIVERIES = 4096
_DIMENSIONS = {'c': 'C', 'compute': 'C', 'd': 'D', 'data': 'D', 'r': 'R', 'runtime': 'R'}
_AXIS_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,63}$')
_DIM_AUTO_RE = re.compile(r'^\s*auto\s*$', re.IGNORECASE)
_DIM_X_RE = re.compile(r'^\s*[1-9][0-9]*(?:\s*[xX' '\u00d7' r']\s*[1-9][0-9]*)+\s*$')
_DIM_SPACE_RE = re.compile(r'^\s*[1-9][0-9]*(?:\s+[1-9][0-9]*)+\s*$')


def _safe_repr(value) -> str:
    try:
        return repr(value)
    except ValueError:
        return '<integer exceeds Python decimal conversion limit>'


def _normalize_axis_name(raw_key) -> str:
    if not isinstance(raw_key, str):
        raise ValueError(f'dimension_shape axis name must be a string, got {_safe_repr(raw_key)}')
    if not _AXIS_NAME_RE.fullmatch(raw_key):
        raise ValueError(f'Invalid dimension_shape axis name {raw_key!r}')
    return _DIMENSIONS.get(raw_key.lower(), raw_key)


@dataclass(frozen=True)
class DimensionSpec:
    """Canonical N-axis wave dimension specification or deferred 'auto' mode."""

    mode: Literal['auto', 'explicit']
    axes: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in ('auto', 'explicit'):
            raise ValueError(f'dimension_shape mode must be "auto" or "explicit", got {self.mode!r}')
        if not isinstance(self.axes, Mapping):
            raise ValueError('dimension_shape axes must be a mapping')
        copied = dict(self.axes)
        object.__setattr__(self, 'axes', copied)
        if self.mode == 'auto':
            if copied:
                raise ValueError('dimension_shape "auto" mode cannot declare explicit axes')
            return
        if not copied:
            raise ValueError('dimension_shape "explicit" mode requires at least one axis')
        prod = 1
        seen_lower: set[str] = set()
        for axis, width in copied.items():
            norm = _normalize_axis_name(axis)
            if norm != axis or norm.lower() in seen_lower:
                raise ValueError(f'Invalid or duplicate dimension_shape axis {axis!r}')
            seen_lower.add(norm.lower())
            if type(width) is not int or width < 1:
                raise ValueError(f'dimension_shape[{axis!r}] must be an integer >= 1')
            if width > MAX_DELIVERIES or prod * width > MAX_DELIVERIES:
                raise ValueError(f'dimension_shape product exceeds maximum {MAX_DELIVERIES}')
            prod *= width

    @property
    def is_auto(self) -> bool:
        return self.mode == 'auto'

    @property
    def total(self) -> int:
        return 0 if self.mode == 'auto' else math.prod(self.axes.values())

    @property
    def ndim(self) -> int:
        return len(self.axes)


def parse_dimension_spec(spec, *, max_total: int = MAX_DELIVERIES) -> DimensionSpec:
    """Normalize 'auto', None, an N-axis string ('2x8', '4x2x4', '2x4x4x2'), or an {axis: width} map."""
    if type(max_total) is not int or not (1 <= max_total <= MAX_DELIVERIES):
        raise ValueError(f'max_total must be an integer in 1..{MAX_DELIVERIES}')
    if spec is None:
        return DimensionSpec('auto')
    if isinstance(spec, DimensionSpec):
        if spec.mode == 'explicit' and spec.total > max_total:
            raise ValueError(f'dimension_shape product {spec.total} exceeds maximum {max_total}')
        return spec
    if isinstance(spec, str):
        if _DIM_AUTO_RE.fullmatch(spec):
            return DimensionSpec('auto')
        if _DIM_X_RE.fullmatch(spec) or _DIM_SPACE_RE.fullmatch(spec):
            tokens = re.findall(r'[0-9]+', spec)
            max_digits = len(str(max_total))
            widths: list[int] = []
            prod = 1
            for tok in tokens:
                if len(tok) > max_digits:
                    raise ValueError(f'dimension_shape product exceeds maximum {max_total}')
                width = int(tok)
                if width > max_total or prod * width > max_total:
                    raise ValueError(f'dimension_shape product exceeds maximum {max_total}')
                prod *= width
                widths.append(width)
            if len(widths) == 3:
                axes = dict(zip('CDR', widths))
            else:
                axes = {f'axis_{idx}': width for idx, width in enumerate(widths)}
            return DimensionSpec('explicit', axes)
        raise ValueError(
            f'Invalid dimension_shape {spec!r}; expected "auto", an N-axis string like "4x2x4" or "2x8", '
            f'or an {{axis: width}} mapping with product <= {max_total}'
        )
    if isinstance(spec, Mapping):
        if not spec:
            raise ValueError('dimension_shape mapping must specify at least one axis')
        axes = {}
        seen_lower: set[str] = set()
        prod = 1
        for raw_key, width in spec.items():
            axis = _normalize_axis_name(raw_key)
            if axis.lower() in seen_lower:
                raise ValueError(f'Duplicate dimension_shape axis {axis!r}')
            seen_lower.add(axis.lower())
            if type(width) is not int or width < 1:
                raise ValueError(
                    f'dimension_shape[{raw_key!r}] must be a positive integer, got {_safe_repr(width)}'
                )
            if width > max_total or prod * width > max_total:
                raise ValueError(f'dimension_shape product exceeds maximum {max_total}')
            prod *= width
            axes[axis] = width
        if set(axes) == set('CDR'):
            axes = {key: axes[key] for key in 'CDR'}
        return DimensionSpec('explicit', axes)
    raise ValueError(
        f'dimension_shape must be "auto", a positive-integer N-axis string, or a mapping; got {type(spec).__name__}'
    )


def parse_dimension_shape(spec, *, max_total: int = MAX_DELIVERIES) -> dict[str, int]:
    """Normalize an explicit N-axis shape into a canonical {axis: width} dict (product <= 4096)."""
    if spec is None:
        raise ValueError('dimension_shape must specify positive integer widths (or use parse_dimension_spec for auto)')
    parsed = parse_dimension_spec(spec, max_total=max_total)
    if parsed.mode == 'auto':
        raise ValueError('dimension_shape "auto" requires inference via infer_dimension_shape()')
    return dict(parsed.axes)


def _exact_kth_root(n: int, k: int) -> int:
    """Return exact integer floor(n ** (1 / k)) without IEEE-754 float truncation."""
    if k <= 1 or n <= 1:
        return max(1, n)
    est = max(1, int(round(n ** (1.0 / k))))
    while (est + 1) ** k <= n:
        est += 1
    while est > 1 and est ** k > n:
        est -= 1
    return est


def _axis_caps(active_widths: Mapping[str, int], cartesian_cap: int) -> dict[str, int]:
    """Compute exact integer per-axis caps whose product stays <= cartesian_cap."""
    if type(cartesian_cap) is not int or cartesian_cap < 1:
        raise ValueError('cartesian_cap must be a positive integer')
    caps = {axis: max(1, int(width)) for axis, width in active_widths.items()}
    if not caps or math.prod(caps.values()) <= cartesian_cap:
        return caps

    out = {axis: 1 for axis, width in caps.items() if width == 1}
    rem_axes = [axis for axis, width in caps.items() if width > 1]
    rem_budget = cartesian_cap

    while rem_axes:
        root = _exact_kth_root(rem_budget, len(rem_axes))
        small = [axis for axis in rem_axes if caps[axis] <= root]
        if not small:
            break
        for axis in small:
            out[axis] = caps[axis]
            rem_budget //= caps[axis]
            rem_axes.remove(axis)

    if rem_axes:
        base = _exact_kth_root(rem_budget, len(rem_axes))
        for axis in rem_axes:
            out[axis] = min(caps[axis], base)
        cur_prod = math.prod(out[axis] for axis in rem_axes)
        while True:
            growable = [
                axis for axis in rem_axes
                if out[axis] < caps[axis] and (cur_prod // out[axis]) * (out[axis] + 1) <= rem_budget
            ]
            if not growable:
                break
            best = max(growable, key=lambda axis: (caps[axis] / out[axis], caps[axis] - out[axis]))
            cur_prod = (cur_prod // out[best]) * (out[best] + 1)
            out[best] += 1

    return {axis: out[axis] for axis in caps}


def _divisors(n: int) -> list[int]:
    small, large = [], []
    for d in range(1, math.isqrt(n) + 1):
        if n % d == 0:
            small.append(d)
            if d * d != n:
                large.append(n // d)
    return small + large[::-1]


def _best_factorization(target: int, caps: list[int]) -> list[int] | None:
    k = len(caps)
    if k == 0:
        return [] if target == 1 else None
    if target == 1:
        return [1] * k
    if k <= 4:
        suffix = [1] * (k + 1)
        for i in range(k - 1, -1, -1):
            suffix[i] = min(target, suffix[i + 1] * caps[i])
        if suffix[0] < target:
            return None
        best_key = None
        best_sol: list[int] | None = None
        current = [1] * k

        def dfs(idx: int, rem: int) -> None:
            nonlocal best_key, best_sol
            if idx == k - 1:
                if rem <= caps[idx]:
                    current[idx] = rem
                    ones = sum(1 for w in current if w == 1)
                    key = (ones, max(current) - min(current), sum(current), tuple(-w for w in current))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_sol = current.copy()
                return
            for d in _divisors(rem):
                if d > caps[idx]:
                    break
                nxt = rem // d
                if nxt <= suffix[idx + 1]:
                    current[idx] = d
                    dfs(idx + 1, nxt)

        dfs(0, target)
        return best_sol

    primes: list[int] = []
    rem = target
    d = 2
    while d * d <= rem:
        while rem % d == 0:
            primes.append(d)
            rem //= d
        d += 1
    if rem > 1:
        primes.append(rem)
    widths = [1] * k
    for p in sorted(primes, reverse=True):
        eligible = [i for i in range(k) if widths[i] * p <= caps[i]]
        if not eligible:
            return None
        pick = min(eligible, key=lambda i: (widths[i], -caps[i], i))
        widths[pick] *= p
    return widths


def infer_dimension_shape(
    deliveries_per_run: int | None = None,
    fixed_axes: Mapping[str, int] | Sequence[str] | None = None,
    available_slot_counts: Mapping[str, int] | None = None,
    *,
    deliveries: int | None = None,
    max_total: int = MAX_DELIVERIES,
) -> dict[str, int]:
    """Deterministically infer an N-axis dimension shape for 'auto' waves (#446)."""
    if type(max_total) is not int or not (1 <= max_total <= MAX_DELIVERIES):
        raise ValueError(f'max_total must be an integer in 1..{MAX_DELIVERIES}')
    if deliveries_per_run is not None and deliveries is not None and deliveries_per_run != deliveries:
        raise ValueError('Conflicting deliveries_per_run and deliveries values')
    target_n = deliveries_per_run if deliveries_per_run is not None else deliveries
    if type(target_n) is not int or not (1 <= target_n <= max_total):
        raise ValueError(f'deliveries_per_run must be an integer in 1..{max_total}')

    fixed: dict[str, int] = {}
    if fixed_axes is not None:
        if isinstance(fixed_axes, Mapping):
            for raw_k, width in fixed_axes.items():
                axis = _normalize_axis_name(raw_k)
                if type(width) is not int or width < 1:
                    raise ValueError(f'fixed_axes[{raw_k!r}] must be an integer >= 1')
                fixed[axis] = width
        elif isinstance(fixed_axes, Sequence) and not isinstance(fixed_axes, (str, bytes)):
            for raw_k in fixed_axes:
                fixed[_normalize_axis_name(raw_k)] = 1
        else:
            raise ValueError('fixed_axes must be a mapping of {axis: width} or sequence of axis names')
    fixed_prod = math.prod(fixed.values()) if fixed else 1
    if fixed_prod > max_total:
        raise ValueError(f'fixed_axes product {fixed_prod} exceeds maximum {max_total}')

    avail: dict[str, int] = {}
    if available_slot_counts is not None:
        if not isinstance(available_slot_counts, Mapping):
            raise ValueError('available_slot_counts must be a mapping of {axis: count}')
        for raw_k, count in available_slot_counts.items():
            axis = _normalize_axis_name(raw_k)
            if type(count) is not int or count < 1:
                raise ValueError(f'available_slot_counts[{raw_k!r}] must be an integer >= 1')
            avail[axis] = count

    if avail:
        axes_order = list(avail.keys())
        for axis in fixed:
            if axis not in axes_order:
                axes_order.append(axis)
    else:
        axes_order = ['C', 'D', 'R']
        for axis in fixed:
            if axis not in axes_order:
                axes_order.append(axis)

    result = {axis: fixed[axis] for axis in axes_order if axis in fixed}
    budget = max_total // fixed_prod
    free_axes = [axis for axis in axes_order if axis not in fixed]
    varying: list[str] = []
    caps: list[int] = []
    for axis in free_axes:
        cap = avail[axis] if axis in avail else budget
        if cap <= 1:
            result[axis] = 1
        else:
            varying.append(axis)
            caps.append(min(cap, budget))

    if not varying:
        return {axis: result.get(axis, 1) for axis in axes_order}

    needed = max(1, math.ceil(target_n / fixed_prod))
    eff_target = min(needed, budget)
    avail_prod = math.prod(caps)
    if avail_prod <= eff_target:
        result.update(_axis_caps(dict(zip(varying, caps)), budget))
        return {axis: result[axis] for axis in axes_order}

    chosen: list[int] | None = None
    for m in range(eff_target, min(budget, avail_prod) + 1):
        sol = _best_factorization(m, caps)
        if sol is not None:
            chosen = sol
            break
    if chosen is None:
        result.update(_axis_caps(dict(zip(varying, caps)), budget))
    else:
        for axis, width in zip(varying, chosen):
            result[axis] = width
    return {axis: result[axis] for axis in axes_order}


def _slot_dimension(slot):
    def prefix(value):
        return _DIMENSIONS.get(re.split(r'[:_.-]', value.lower(), maxsplit=1)[0])

    explicit = getattr(slot, 'dimension', None)
    if explicit is not None:
        if not isinstance(explicit, str):
            raise ValueError(f'Invalid dimension for slot {slot.name}: {explicit}')
        cleaned = explicit.strip()
        canonical = _DIMENSIONS.get(cleaned.lower(), cleaned)
        if _AXIS_NAME_RE.fullmatch(canonical):
            return canonical
        raise ValueError(f'Invalid dimension for slot {slot.name}: {explicit}')
    if slot.name == EXPERT_OFFLOAD:
        return 'D'
    if dimension := prefix(slot.name):
        return dimension
    dimensions = {prefix(trait) for option in slot.options for trait in option.cdr_traits} - {None}
    if len(dimensions) == 1:
        return dimensions.pop()
    raise ValueError(f'Slot {slot.name} needs an explicit dimension')


def _dimension_pool(slots, baseline, width, fixed, future_traits, rules, predictor, priority=None):
    """Keep a bounded beam per number of changes from the control."""
    control = tuple((slot, baseline[slot.name]) for slot in slots)
    if width == 1 or not slots:
        return [control]  # Check fixed selections together with the completed product.

    def rank(selections):
        combo = VariantCombo(tuple(sorted((*fixed, *selections), key=lambda pair: pair[0].name)))
        return (-(priority(combo) if priority else 0), -(predictor(combo) if predictor else 0),
                tuple(option.name for _, option in selections))

    possible = future_traits.copy()
    traits_after_slot = {}
    for slot in reversed(slots):
        traits_after_slot[slot.name] = possible.copy()
        possible.update(trait for option in slot.options if option.name != 'stock' for trait in option.cdr_traits)

    beam = {0: [()]}
    for slot, control_option in control:
        expanded = defaultdict(list)
        for changes, states in beam.items():
            for state in states:
                for option in slot.options:
                    candidate = (*state, (slot, option))
                    combo = VariantCombo((*fixed, *candidate))
                    if _admissible_inputs(combo, rules, traits_after_slot[slot.name]) is not None:
                        expanded[changes + (option is not control_option)].append(candidate)
        beam = {changes: sorted(states, key=rank)[:width] for changes, states in expanded.items()}

    candidates = [(changes, state) for changes, states in beam.items() if changes for state in states]

    def pool_rank(candidate):
        changes, state = candidate
        kernel_rank, score, names = rank(state)
        return kernel_rank, score, changes, names

    candidates.sort(key=pool_rank)
    pool = beam.get(0, []).copy()
    pool.extend(state for _, state in candidates[:width - len(pool)])
    return pool


def _check_quality_parent(slots, choices, target_profile, authority=None):
    """A native selector and a direct export must enforce the same rule as the Scheduler.

    The host owns the read-only Store and expected identity. No paths,
    credentials, inline pass flags or receipts come from the CC payload.
    """
    if not choices:
        return
    from .rsi_predictor_bridge import parent_requires_quality, resolve_previous_best
    from .store import Store

    # A Scheduler call can carry the model and identity without an open Store.
    # In that case consult the same host records as a direct selection.
    model_id = authority[2] if authority and len(authority) > 2 else None
    store, identity = authority[:2] if authority else (None, None)

    if store is None and (pin := os.environ.get('FACTORY_QUALITY_PARENT')):
        from .lab_quality_report import retained_quality_passes
        host = json.loads(Path(pin).read_bytes())
        expected = host['identity']
        if (target_profile and host['target_profile'] == target_profile
                and (identity is None or identity == expected)):
            with Store.open_readonly(Path(host['store'])) as store:
                if retained_quality_passes(store, host['task_id'], host['evidence_id'],
                                           candidate_id=expected['candidate_id'], choices=dict(choices),
                                           candidate_identity=expected):
                    obs = store.read(host['task_id'], host['evidence_id'])['values']
                    receipt = json.loads(store.artifact_bytes(host['task_id'], obs['artifact_id']))
                    return receipt['plan']
    else:
        with ExitStack() as stack:
            if store is None:
                home = Path(os.environ.get('FACTORY_HOME', '~/.jiuwenswarm-factory')).expanduser()
                if (home / 'factory.sqlite').is_file():
                    store = stack.enter_context(Store.open_readonly(home))
            if not parent_requires_quality(store, slots, choices, target_profile, model_id):
                return
            if resolve_previous_best(store, choices=choices, slots=slots, target_profile=target_profile,
                                     model_id=model_id, expected_quality_identity=identity) is not None:
                return identity
    raise ValueError('The selected parent requires a passing retained Lab quality receipt for its exact identity')


def plan_dimensional_wave(
    slots: Sequence[SlotSpec], *, dimension_shape: DimensionSpec | Mapping[str, int] | str | None = None,
    parent_winner: dict[str, str] | None = None, max_combos: int | None = None,
    tactics_ledger=None, predictor: Callable[[VariantCombo], float] | None = None,
    ranking_mode: str = 'per_dimension', cartesian_cap: int = 4096,
    include_stock_control: bool = True, telemetry_out: dict | None = None, fixed_controls=None,
    kernel_profile=None, kernel_profile_path=None, profile_bindings=None, release_store=None,
    model_fully_resident: bool | None = None, screened_out=None, screening_context=None,
    target_profile: str | None = None, quality_authority=None, tactic_history=None, base_commit=None,
) -> list[VariantCombo]:
    """Plan a bounded Cartesian wave from sealed options on the original source base.

    The parent maps slot names to option names and replaces stock as the control.
    Width-one dimensions keep their control selections. A winner-only request uses
    the exploration batch's default limit of 16 unless a limit is supplied.
    The ledger supplies negative rule rows. A predictor can score partial selections
    within a dimension, with larger scores preferred.
    A fully resident wave requires verified residency of all its packs on the target.
    """
    profile = None
    if kernel_profile is not None or kernel_profile_path is not None:
        from .profile_measurements import load_profile
        profile = load_profile(kernel_profile, path=kernel_profile_path)
    if profile:
        from .profile_bindings import release_bindings

        reported_target = profile['provenance'].get('target_profile')
        if reported_target and target_profile and reported_target != target_profile:
            raise ValueError('Kernel profile targets a different wave profile')
        target_profile = target_profile or reported_target
        profile_bindings = release_bindings(slots, store=release_store, legacy=profile_bindings)
    priority = _kernel_priority(profile, profile_bindings) if profile else None
    if max_combos is not None and (type(max_combos) is not int or max_combos < 0):
        raise ValueError('max_combos must be a nonnegative integer')
    parsed_spec: DimensionSpec | None = None
    if dimension_shape is not None:
        parsed_spec = parse_dimension_spec(dimension_shape)

    validate_slot_disjointness(slots)
    ordered = sorted(_eligible_slots(slots, model_fully_resident, dimensional=True, screened_out=screened_out,
                                    screening_context=screening_context),
                     key=lambda slot: slot.name)
    options = {slot.name: {option.name: option for option in slot.options} for slot in ordered}
    if parent_winner is not None and (not isinstance(parent_winner, Mapping) or any(
        slot not in options or not isinstance(choice, str) or choice not in options[slot]
        for slot, choice in parent_winner.items()
    )):
        raise ValueError('parent_winner must name declared slots and options')
    if max_combos == 0:
        return []
    parent = parent_winner or {}
    _check_quality_parent(ordered, parent, target_profile, quality_authority)
    keep_stock = fixed_controls is not None and include_stock_control and parent
    fixed_controls = fixed_controls or set()
    baseline = {name: by_name[parent.get(name, 'stock')] for name, by_name in options.items()}
    slot_dims = {slot.name: _slot_dimension(slot) for slot in ordered}
    discovered_axes: list[str] = []
    for slot in ordered:
        if slot.name not in fixed_controls:
            dim = slot_dims[slot.name]
            if dim not in discovered_axes:
                discovered_axes.append(dim)
    if discovered_axes and set(discovered_axes) <= set('CDR'):
        discovered_axes = [ax for ax in 'CDR' if ax in discovered_axes]

    if parsed_spec is None:
        max_combos = 16 if max_combos is None else max_combos
        axis_names = list('CDR') if (not discovered_axes or set(discovered_axes) <= set('CDR')) else discovered_axes
        shape = dict.fromkeys(axis_names, max_combos)
    elif parsed_spec.is_auto:
        avail_counts: dict[str, int] = {}
        auto_fixed: dict[str, int] = {}
        for ax in (discovered_axes or list('CDR')):
            ax_slots = [s for s in ordered if s.name not in fixed_controls and slot_dims[s.name] == ax]
            if not ax_slots:
                avail_counts[ax] = 1
                auto_fixed[ax] = 1
            else:
                prod_opts = 1
                for s in ax_slots:
                    prod_opts = min(MAX_DELIVERIES, prod_opts * max(1, len(s.options)))
                avail_counts[ax] = prod_opts
                if prod_opts == 1:
                    auto_fixed[ax] = 1
        eff_cap = min(cartesian_cap, MAX_DELIVERIES)
        max_avail = math.prod(avail_counts.values()) if avail_counts else 1
        target_n = max(1, min(max_combos, eff_cap) if max_combos is not None else min(16, max_avail, eff_cap))
        shape = infer_dimension_shape(
            target_n,
            fixed_axes=auto_fixed or None,
            available_slot_counts=avail_counts,
            max_total=eff_cap,
        )
    else:
        shape = dict(parsed_spec.axes)
        if (
            discovered_axes
            and all(re.fullmatch(r'axis_[0-9]+', ax) for ax in shape)
            and not (set(shape) & set(discovered_axes))
        ):
            widths_list = list(shape.values())
            mapped = dict(zip(discovered_axes, widths_list))
            for extra_dim in discovered_axes[len(widths_list):]:
                mapped[extra_dim] = 1
            for extra_key, extra_val in list(shape.items())[len(discovered_axes):]:
                mapped[extra_key] = extra_val
            shape = mapped

    dimensions: dict[str, list[SlotSpec]] = {key: [] for key in shape}
    for slot in ordered:
        if slot.name not in fixed_controls:
            dim = slot_dims[slot.name]
            if dim not in dimensions:
                dimensions[dim] = []
                shape[dim] = 1
            dimensions[dim].append(slot)

    pinned = tuple((slot, baseline[slot.name]) for slot in ordered if slot.name in fixed_controls)
    fixed = pinned + tuple((slot, baseline[slot.name]) for key, group in dimensions.items()
                           if shape[key] == 1 for slot in group)
    varying_traits = {key: {trait for slot in group for option in slot.options
                            if option.name != 'stock' for trait in option.cdr_traits}
                      for key, group in dimensions.items() if shape[key] > 1}
    rules = tuple(tactics_ledger or ())
    history = None
    if ranking_mode == 'post_cartesian':
        history = post_cartesian_predictor.WaveHistory(
            tactic_history, rules, slot_names=options.keys(), target_profile=target_profile,
            model_id=quality_authority[2] if quality_authority and len(quality_authority) > 2 else None,
            base_commit=base_commit or (screening_context or {}).get('base_commit'),
        )
        rules = history.rules
    memory_budget = None
    if history is not None and model_fully_resident and target_profile:
        spec = targets.hardware_spec(target_profile)
        memory_budget = spec['usable_vram_gib'] - spec['kv_reserve_gib']

    def fits_resident_budget(inputs):
        size = inputs['pack'].get('size_gb')
        return not (memory_budget is not None and type(size) in (int, float) and size > memory_budget)

    stock_control = None
    if keep_stock:
        stock = VariantCombo(tuple((slot, options[slot.name]['stock']) for slot in ordered))
        inputs = _admissible_inputs(stock, rules)
        if (any(option.name != 'stock' for option in baseline.values())
                and inputs is not None and fits_resident_budget(inputs)):
            stock_control = stock
    if ranking_mode not in ('per_dimension', 'post_cartesian'):
        raise ValueError(f'Unknown ranking_mode {ranking_mode!r}; expected per_dimension or post_cartesian')

    # Precompute static cross-slot conflict flags once per wave (zero behavioral change).
    slot_names = tuple(slot.name for slot in ordered)
    n_slots = len(slot_names)
    has_trait_constraints = any(
        (opt.requires_traits or opt.conflicts_with_traits)
        for slot in ordered for opt in slot.options if opt.name != 'stock'
    )
    env_conflict_possible = _field_conflict_possible(ordered, 'env_flags')
    launch_conflict_possible = _field_conflict_possible(ordered, 'launch_flags')
    pred_conflict_possible = _prediction_conflict_possible(ordered)
    pack_slot_indices = tuple(
        idx for idx, slot in enumerate(ordered)
        if any('pack' in opt.prediction_inputs for opt in slot.options)
    )
    has_rules = bool(rules)

    def _fast_admissible_pack(combo: VariantCombo) -> tuple[bool, str | None, object]:
        """Fast check equivalent to _admissible_inputs after traits are already verified.

        Returns (ok, pack_id, pack_size_gb).
        """
        sel = combo.selections
        if env_conflict_possible and _has_field_conflict(sel, 'env_flags'):
            return False, None, None
        if launch_conflict_possible and _has_field_conflict(sel, 'launch_flags'):
            return False, None, None
        if pred_conflict_possible:
            inputs = _prediction_inputs(combo)
            if inputs is None:
                return False, None, None
            pack = inputs['pack']
            pack_id = pack.get('id')
            pack_size = pack.get('size_gb')
        else:
            pack_id = None
            pack_size = None
            for idx in pack_slot_indices:
                pack = sel[idx][1].prediction_inputs.get('pack')
                if pack:
                    if 'id' in pack:
                        pack_id = pack['id']
                    if 'size_gb' in pack:
                        pack_size = pack['size_gb']
        if has_rules:
            links = {tactic for _, option in sel for tactic in option.tactic_ids}
            if ledger.matrix_blocked(rules, combo.choices, pack_id, links):
                return False, None, None
        return True, pack_id, pack_size

    if ranking_mode == 'post_cartesian' or priority:
        # Profile-aware ranking compares candidates across dimensions before
        # spending the wave budget. The same bounded Cartesian guard applies.
        # Step A (Prune) -> Step B' (Bounded Cartesian Compose) -> Step C' (Joint Predictor & Top-N + Anchor)
        per_slot_opts = []
        for slot in ordered:
            dim = slot_dims[slot.name]
            if shape.get(dim, 1) == 1 or slot.name in fixed_controls:
                per_slot_opts.append([(slot, baseline[slot.name])])
            else:
                per_slot_opts.append([(slot, opt) for opt in slot.options])
        raw_total = 1
        for group in per_slot_opts:
            raw_total *= max(len(group), 1)

        binding_affinity = (_kernel_priority(profile, profile_bindings, allow_fallback=False)
                            if history is not None and profile else None)
        slot_name_set = set(slot_names)
        attempt_opt_tuples: set[tuple[str, ...]] = set()
        if history is not None and history.attempts:
            for ckey in history.attempts:
                if all(sname in slot_name_set for sname, _ in ckey):
                    kmap = dict(ckey)
                    attempt_opt_tuples.add(tuple([kmap.get(sn, 'stock') for sn in slot_names]))

        def history_rank(combo, pack_id, opt_names=None):
            affinity = priority(combo) if priority else 0.0
            if history is None:
                return affinity, None
            alignment = post_cartesian_predictor.bottleneck_alignment(combo, profile['bottleneck_class']) if profile else 0
            if not attempt_opt_tuples:
                return affinity + alignment, None
            if opt_names is not None:
                if opt_names not in attempt_opt_tuples:
                    return affinity + alignment, None
            evidence = max(alignment, binding_affinity(combo)) if binding_affinity else 0.0
            return affinity + alignment, history.decision(combo.choices, pack_id, profile=profile, affinity=evidence)

        sel_already_sorted = False
        if raw_total <= cartesian_cap and (not priority or ranking_mode == 'post_cartesian'):
            raw_iter = product(*per_slot_opts)
            sel_already_sorted = True
        else:
            caps = _axis_caps({key: shape[key] for key in dimensions}, cartesian_cap)
            pools = []

            def beam_priority(combo):
                # A complete choice can be ranked against exact history even
                # inside a beam when all other dimensions are pinned.
                if len(combo.selections) == len(ordered):
                    inputs = _prediction_inputs(combo)
                    if inputs is None or not fits_resident_budget(inputs):
                        return -math.inf
                    affinity, decision = history_rank(combo, inputs['pack'].get('id'))
                    return -math.inf if decision == 'blocked' else affinity
                return priority(combo) if priority else 0.0

            for key, group in dimensions.items():
                future = set().union(*(traits for other, traits in varying_traits.items() if other != key))
                soft_w = caps[key] if shape[key] > 1 else 1
                pools.append(_dimension_pool(group, baseline, soft_w, fixed, future, rules, predictor,
                                             beam_priority if history is not None else priority))
            # Precompute canonical sort permutation once for all combinations yielded by product(*pools).
            flat_slots = [slot.name for slot, _ in pinned]
            for pool in pools:
                if pool:
                    flat_slots.extend(slot.name for slot, _ in pool[0])
            perm = tuple(sorted(range(len(flat_slots)), key=flat_slots.__getitem__))
            if pinned:
                def _ordered_pool_iter():
                    for sel in product(*pools):
                        flat = (*pinned, *(pair for dim_sel in sel for pair in dim_sel))
                        yield tuple(flat[i] for i in perm)
            else:
                def _ordered_pool_iter():
                    for sel in product(*pools):
                        flat = tuple(pair for dim_sel in sel for pair in dim_sel)
                        yield tuple(flat[i] for i in perm)
            raw_iter = islice(_ordered_pool_iter(), cartesian_cap)
            sel_already_sorted = True

        admissible_combos = []
        memory_pruned_count = 0
        trait_pruned_count = 0
        ledger_rule_pruned_count = 0
        rejection_samples: list[dict] = []
        for sel in raw_iter:
            combo = VariantCombo(sel if sel_already_sorted else tuple(sorted(sel, key=lambda pair: pair[0].name)))
            if has_trait_constraints:
                ok_traits, trait_problems = validate_combo_traits(combo)
                if not ok_traits:
                    trait_pruned_count += 1
                    if len(rejection_samples) < 24:
                        rejection_samples.append({
                            'stage': 'trait_admissibility',
                            'choices': combo.choices,
                            'reason': '; '.join(trait_problems[:3]),
                        })
                    continue
            ok_adm, pack_id, pack_size = _fast_admissible_pack(combo)
            if not ok_adm:
                ledger_rule_pruned_count += 1
                if len(rejection_samples) < 24:
                    rejection_samples.append({
                        'stage': 'tactics_ledger',
                        'choices': combo.choices,
                        'reason': 'blocked by tactics ledger rule',
                    })
                continue
            if memory_budget is not None and type(pack_size) in (int, float) and pack_size > memory_budget:
                memory_pruned_count += 1
                if len(rejection_samples) < 24:
                    rejection_samples.append({
                        'stage': 'memory_budget',
                        'choices': combo.choices,
                        'reason': f'pack size {pack_size} GB exceeds resident budget {memory_budget} GB',
                    })
                continue
            admissible_combos.append((combo, pack_id, tuple([pair[1].name for pair in combo.selections])))
        pruned_count = trait_pruned_count + ledger_rule_pruned_count

        anchor_names = tuple([baseline[name].name for name in slot_names])
        stock_names = ('stock',) * n_slots
        anchor_differs_stock = anchor_names != stock_names
        anchor, candidates = None, []
        for combo, pack_id, opt_names in admissible_combos:
            if opt_names == anchor_names:
                anchor = combo
            elif anchor_differs_stock and opt_names == stock_names:
                stock_control = combo
            else:
                candidates.append((combo, pack_id, opt_names))
        anchors = [anchor] if anchor is not None else []
        if stock_control is not None and (include_stock_control or not anchors):
            anchors.append(stock_control)

        scored = []
        history_pruned_count = revisited_count = 0
        baseline_opts = tuple([baseline[name] for name in slot_names])
        simple_rank = (priority is None and profile is None)
        for combo, pack_id, opt_names in candidates:
            if simple_rank:
                affinity = 0.0
                if attempt_opt_tuples and opt_names in attempt_opt_tuples:
                    decision = history.decision(combo.choices, pack_id, profile=None, affinity=0.0)
                else:
                    decision = None
            else:
                affinity, decision = history_rank(combo, pack_id, opt_names)
            if decision == 'blocked':
                history_pruned_count += 1
                continue
            if decision == 'revisited':
                revisited_count += 1
            sc = float(predictor(combo)) if predictor is not None else 0.0
            neg_sc = -sc if math.isfinite(sc) else math.inf
            if priority:
                n_diff = sum([combo.selections[i][1] is not baseline_opts[i] for i in range(n_slots)])
                scored.append((-affinity, neg_sc, n_diff, opt_names, sc, combo))
            else:
                scored.append((-affinity, neg_sc, opt_names, sc, combo))
        scored.sort()

        limit = max_combos if max_combos is not None else math.prod(shape.values())
        selected = list(anchors[:limit])
        anchor_count = len(selected)
        budget = limit - anchor_count
        ranked = [item[-1] for item in scored]
        if history is not None:
            groups = {dim: tuple([slot.name for slot in group]) for dim, group in dimensions.items()
                      if shape[dim] > 1 and any(len(slot.options) > 1 for slot in group)}
            if post_cartesian_predictor.select_diverse is _DEFAULT_SELECT_DIVERSE:
                selected.extend(_select_diverse_fast(ranked, groups, budget, _canonical_layout=True))
            else:
                selected.extend(post_cartesian_predictor.select_diverse(ranked, groups, budget))
        else:
            selected.extend(ranked[:budget])

        if telemetry_out is not None:
            score_by_opt_names = {
                item[-3]: (round(item[-2], 4) if math.isfinite(item[-2]) else None)
                for item in scored
            }
            telemetry_out.update({
                'ranking_mode': ranking_mode,
                **({'kernel_bottleneck': profile['bottleneck_class']} if priority else {}),
                'raw_cartesian_count': raw_total,
                'trait_pruned_count': trait_pruned_count,
                'ledger_rule_pruned_count': ledger_rule_pruned_count,
                'pruned_count': pruned_count + memory_pruned_count + history_pruned_count,
                'admissible_count': len(admissible_combos) - history_pruned_count,
                'surviving_count': len(selected),
                'anchor_count': anchor_count,
                'new_candidate_count': len(selected) - anchor_count,
                'rejection_samples': rejection_samples,
                'selected_scores': [
                    {
                        'choices': c.choices,
                        'score': score_by_opt_names.get(tuple([pair[1].name for pair in c.selections])),
                        'is_anchor': idx < anchor_count,
                    }
                    for idx, c in enumerate(selected)
                ],
                **(dict(history_pruned_count=history_pruned_count, memory_pruned_count=memory_pruned_count,
                        history_revisited_count=revisited_count) if history is not None else {}),
                'top_scored': [
                    {'choices': item[-1].choices, 'score': round(item[-2], 4) if math.isfinite(item[-2]) else None}
                    for item in scored[:12]
                ],
            })
        return selected

    pools = []
    for key, group in dimensions.items():
        future = set().union(*(traits for other, traits in varying_traits.items() if other != key))
        pools.append(_dimension_pool(group, baseline, shape[key], fixed, future, rules, predictor))

    flat_slots = [slot.name for slot, _ in pinned]
    for pool in pools:
        if pool:
            flat_slots.extend(slot.name for slot, _ in pool[0])
    perm = tuple(sorted(range(len(flat_slots)), key=flat_slots.__getitem__))
    need_perm = perm != tuple(range(len(perm)))

    batch = []
    for selections in product(*pools):
        flat = (*pinned, *(pair for dimension in selections for pair in dimension)) if pinned else tuple(pair for dimension in selections for pair in dimension)
        combo = VariantCombo(tuple(flat[i] for i in perm) if need_perm else flat)
        if has_trait_constraints and not validate_combo_traits(combo)[0]:
            continue
        ok_adm, _, _ = _fast_admissible_pack(combo)
        if ok_adm:
            batch.append(combo)
            if len(batch) == max_combos:
                break
    if stock_control is not None:
        stock_names = tuple(opt.name for _, opt in stock_control.selections)
        if not any(tuple(opt.name for _, opt in combo.selections) == stock_names for combo in batch):
            batch.insert(1, stock_control)
            if max_combos is not None:
                batch = batch[:max_combos]
    if telemetry_out is not None:
        telemetry_out.update({
            'ranking_mode': 'per_dimension',
            'surviving_count': len(batch),
        })
    return batch


def rebase_matrix_on_winner(
    winner_commit: str,
    parent_choices: Mapping[str, str],
    new_slots: Sequence[SlotSpec],
    *,
    locked_slots: Sequence[SlotSpec] = (),
) -> StackedMatrixSpec:
    """Prepare a Gen-2+ disjoint matrix stacked on top of a Lab-selected winner commit.

    Validates disjointness across new_slots, and if locked_slots are provided, verifies
    that new_slots do not overlap any locked slot's owned paths unless a merge_hook is set.
    """
    if not isinstance(winner_commit, str) or not winner_commit.strip():
        raise ValueError('winner_commit must be a non-empty git commit hash')
    validate_slot_disjointness(new_slots)
    if locked_slots:
        locked_names = {slot.name for slot in locked_slots}
        new_names = {slot.name for slot in new_slots}
        overlap_names = sorted(locked_names & new_names)
        if overlap_names:
            raise ValueError(f'Locked slots cannot be redefined in new_slots: {", ".join(overlap_names)}')
        validate_slot_disjointness([*locked_slots, *new_slots])
    return StackedMatrixSpec(
        base_commit=winner_commit.strip(),
        parent_choices=dict(parent_choices),
        slots=tuple(sorted(new_slots, key=lambda slot: slot.name)),
    )


def _serialize_combo_entry(combo: VariantCombo, compiled_receipts: Mapping[str, Mapping] | None) -> dict:
    env_flags = _merge_fields(combo.selections, 'env_flags')
    launch_flags = _merge_fields(combo.selections, 'launch_flags')
    active_parts = [f'{slot.name}={opt.name}' for slot, opt in combo.selections if opt.name != 'stock']
    label = '+'.join(opt.name for _, opt in combo.selections if opt.name != 'stock') or 'stock'
    entry = {
        'label': label,
        'active_slots': active_parts,
        'choices': combo.choices,
        'env_flags': env_flags,
        'launch_flags': launch_flags,
        'cdr_traits': sorted(_active_traits(combo)),
        'gate_policy': effective_gate_policy(combo),
        'order': len(active_parts),
    }
    if compiled_receipts and label in compiled_receipts:
        entry['compiled_receipt'] = dict(compiled_receipts[label])
    return entry


def export_screening_handoff(
    output_path: Path | str,
    *,
    campaign_id: str,
    model_id: str,
    model_sha256: str,
    base_commit: str,
    slots: Sequence[SlotSpec],
    tier1_combos: Sequence[VariantCombo],
    tier2_combos: Sequence[VariantCombo] = (),
    compiled_receipts: Mapping[str, Mapping] | None = None,
    parent_winner: Mapping | None = None,
    model_fully_resident: bool | None = None,
    target_profile: str | None = None,
) -> dict:
    """Seal Lab deliveries and any known residency of the pinned model pack."""
    validate_slot_disjointness(slots)
    slots = _eligible_slots(slots, model_fully_resident)
    _check_quality_parent(slots, parent_winner, target_profile)
    if target_profile is not None and (not isinstance(target_profile, str) or not target_profile.strip()):
        raise ValueError('target_profile must be a nonempty string when supplied')
    if model_fully_resident:
        if parent_winner and any(_is_expert_offload(slot, option) for slot, option in parent_winner.items()):
            raise ValueError('parent_winner uses expert offload with a fully resident model')

        def uses_expert_offload(combo):
            return any(_is_expert_offload(slot.name, option.name) for slot, option in combo.selections)

        tier1_combos = [combo for combo in tier1_combos if not uses_expert_offload(combo)]
        tier2_combos = [combo for combo in tier2_combos if not uses_expert_offload(combo)]
    declared_options = {(slot.name, option.name): screening_option_sha256(slot, option)
                        for slot in slots for option in slot.options}
    for combo in (*tier1_combos, *tier2_combos):
        if any(declared_options.get((slot.name, option.name)) != screening_option_sha256(slot, option)
               for slot, option in combo.selections):
            raise ValueError('A screening combo differs from its declared slot options')
    slot_rows = []
    for slot in sorted(slots, key=lambda s: s.name):
        slot_rows.append({
            'name': slot.name,
            'owned_paths': list(slot.owned_paths),
            'options': [
                {
                    'name': opt.name,
                    'patch_sha256': opt.patch_sha256 or (hashlib.sha256(opt.patch).hexdigest() if opt.patch else None),
                    'env_flags': dict(opt.env_flags),
                    'launch_flags': dict(opt.launch_flags),
                    'tactic_ids': list(opt.tactic_ids),
                    'option_sha256': declared_options[slot.name, opt.name],
                }
                for opt in slot.options
            ],
        })
    payload = {
        'schema': 'factory.lab-handoff-manifest/1',
        'campaign_id': campaign_id,
        'model_id': model_id,
        'model_sha256': model_sha256,
        'base_commit': base_commit,
        'parent_winner': dict(parent_winner) if parent_winner else None,
        'slots': slot_rows,
        'screening_plan': {
            'strategy': 'phase1_main_effects_then_phase2_topk_interactions',
            'tier1_main_effects': [_serialize_combo_entry(c, compiled_receipts) for c in tier1_combos],
            'tier2_combinations': [_serialize_combo_entry(c, compiled_receipts) for c in tier2_combos],
        },
        'summary': {
            'slot_count': len(slot_rows),
            'tier1_count': len(tier1_combos),
            'tier2_count': len(tier2_combos),
            'total_candidates': len(tier1_combos) + len(tier2_combos),
        },
    }
    if model_fully_resident is not None:
        payload['model_fully_resident'] = model_fully_resident
    if target_profile is not None:
        payload['target_profile'] = target_profile
    if model_fully_resident:
        payload['matrix_applicability'] = {EXPERT_OFFLOAD: 'inapplicable_fully_resident'}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    payload['manifest_sha256'] = digest
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n')
    tmp.replace(out)
    return payload


def _check_control(row, plan):
    """Rebuild identity from the fully assembled delivery, never from its quality_identity label."""
    from .release import digest_of

    def check_files(sources, expected):
        hashes = []
        for source, fields, paths in sources:
            hashes.extend(source[field] for field in fields if field in source)
            for field in paths:
                if field in source:
                    path = Path(source[field])
                    if not path.is_file():
                        raise ValueError('Missing control execution file')
                    with path.open('rb') as stream:
                        hashes.append(hashlib.file_digest(stream, 'sha256').hexdigest())
        if not hashes or any(sha != expected for sha in hashes):
            raise ValueError('Control bytes missing or different from the retained quality receipt')

    expected = plan['candidate']
    try:
        build, pack = row['compiled_receipt'], row['model_pack']
        executable = build.get('executable', {})
        member, = pack.get('members', [{}])
        check_files([
            (build, ('binary_sha256', 'engine_sha256', 'executable_sha256'), ('binary_path', 'executable_path')),
            (executable, ('sha256',), ('path',)),
        ], expected['engine_sha256'])
        check_files([
            (pack, ('sha256', 'gguf_sha256', 'model_sha256'), ('path', 'gguf_path', 'model_path')),
            (member, ('sha256',), ('path',)),
        ], expected['model_sha256'])

        # The serialized flags are a sorted map. Preserve the sealed argv order, but
        # consume every flag and value exactly once before accepting that launch.
        flags = dict(row['launch_flags'])
        argv = [part for flag, value in flags.items() for part in ([flag] if value is None else [flag, value])]
        launch = build.get('launch', dict(argv=argv, env=row['env_flags']))
        if 'mounts' in build:
            if 'mounts' in launch and launch['mounts'] != build['mounts']:
                raise ValueError('Control mounts differ from the retained quality receipt')
            launch = dict(launch, mounts=build['mounts'])
        args = iter(launch['argv'])
        for flag in args:
            value = flags.pop(flag)
            if value is not None and next(args, None) != value:
                raise ValueError('Changed control launch flag')
        if (flags or launch['env'] != row['env_flags'] or digest_of(launch) != expected['launch_sha256']
                or build.get('quality_identity', expected) != expected
                or build.get('launch_sha256', expected['launch_sha256']) != expected['launch_sha256']
                or build.get('candidate_id', expected['candidate_id']) != expected['candidate_id']):
            raise ValueError('Control launch differs from the retained quality receipt')
        libraries = plan['protocol']['candidate'].get('libraries')
        if libraries is not None:
            app = {name: sha for name, sha in libraries.items() if not name.startswith('cuda/')}
            if build.get('libraries_sha256') != digest_of(app):
                raise ValueError('Control runtime differs from the retained quality receipt')
        row['launch'] = launch
        build['quality_identity'] = expected
    except (KeyError, TypeError, OSError, AttributeError) as exc:
        raise ValueError('Missing or invalid control execution evidence') from exc


def export_sealed_wave_bundle(
    out_dir: Path | str,
    *,
    campaign_id: str,
    target_profile: str,
    dimension_shape: Mapping[str, int] | str,
    parent_winner: Mapping[str, str] | None,
    combos: Sequence[VariantCombo],
    model_packs: Mapping[str, Mapping],
    compiled_receipts: Mapping[str, Mapping] | None = None,
    profiling: Mapping | None = None,
) -> dict:
    """Seal wave deliveries and a paired decode plan using the shared request ID `decode`.

    The wave control (stock or the parent winner) fills the `stock` arm.
    Model packs are descriptors keyed by pack ID. Options select a pack via
    their predictor inputs, or callers can key a descriptor by combo ID.
    Compiled receipts can be keyed by combo ID or a unique screening label.
    Each delivery and the manifest hash their canonical fields before adding
    `sha256`. The manifest also pins the exact companion plan file bytes.
    """
    from .lab_mailbox import canonical
    from .targets import profile

    def digest(value):
        return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()

    shape = parse_dimension_shape(dimension_shape)
    profile(target_profile)
    parent = dict(parent_winner or {})
    quality_plan = _check_quality_parent([slot for combo in combos for slot, _ in combo.selections],
                                         parent, target_profile)
    selections = [(combo, _serialize_combo_entry(combo, None)) for combo in combos]
    labels = Counter(row["label"] for _, row in selections)
    deliveries = {}
    for combo, row in selections:
        choices = row["choices"]
        control = all(choices.get(slot) == option for slot, option in parent.items()) and all(
            option == parent.get(slot, "stock") for slot, option in choices.items()
        )
        label = row["label"]
        if control:
            combo_id = "stock"
        elif label == "stock" or labels[label] > 1 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]{0,63}", label):
            combo_id = f"combo-{digest(choices)[:40]}"
        else:
            combo_id = label
        if combo_id in deliveries:
            raise ValueError(f"Duplicate wave combo: {combo_id}")

        inputs = _prediction_inputs(combo)
        if inputs is None:
            raise ValueError(f"Conflicting predictor inputs for {combo_id}")
        pack_id = inputs["pack"].get("id", combo_id)
        if "id" in inputs["pack"] and pack_id not in model_packs:
            raise ValueError(f"No sealed model pack for {combo_id}: {pack_id}")
        if pack_id in model_packs:
            row["model_pack"] = dict(model_packs[pack_id])
        if compiled_receipts:
            receipt = compiled_receipts.get(combo_id)
            if receipt is None and labels[label] == 1:
                receipt = compiled_receipts.get(label)
            if receipt is not None:
                row["compiled_receipt"] = dict(receipt)
        if control and quality_plan:
            _check_control(row, quality_plan)
        row["combo_id"] = combo_id
        row["sha256"] = digest(row)
        deliveries[combo_id] = row

    if "stock" not in deliveries:
        raise ValueError("A sealed wave requires its control combo")
    candidates = sorted(deliveries.keys() - {"stock"})
    plan = {
        "arms": [{"id": "stock", "role": "baseline"}, *(
            {"id": combo_id, "role": "candidate"} for combo_id in candidates
        )],
        "metrics": {"decode_tokens_per_second": {"unit": "tokens/s", "better": "higher"}},
        "tests": [{
            "id": combo_id if "+" not in combo_id else f"measure-{digest(combo_id)[:40]}",
            "arms": ["stock", combo_id],
            "compare": {"base": "stock", "candidate": combo_id},
            "requests": ["decode"],
            "measure": ["decode_tokens_per_second"],
        } for combo_id in candidates],
    }
    if profiling is not None:
        from .kernel_profile import policy

        if options := policy(dict(profiling)):
            if target_profile != 'bluezone-sm89':
                raise ValueError('Kernel profiling requires bluezone-sm89')
            plan['profiling'] = options
    plan_bytes = (canonical(plan) + "\n").encode("utf-8")
    payload = {
        "schema": "factory.wave-handoff/1",
        "campaign_id": campaign_id,
        "target_profile": target_profile,
        "dimension_shape": shape,
        "parent_winner": parent or None,
        "model_packs": dict(model_packs),
        "deliveries": [deliveries[combo_id] for combo_id in ("stock", *candidates)],
        "comparison_plan": plan,
        "comparison_plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
    }
    payload["sha256"] = digest(payload)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for filename, content in (
        ("comparison-plan.json", plan_bytes),
        ("wave-handoff.json", (canonical(payload) + "\n").encode("utf-8")),
    ):
        with NamedTemporaryFile(dir=out, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(content)
                stream.close()
                temporary.replace(out / filename)
            finally:
                temporary.unlink(missing_ok=True)
    return payload
