"""Host-side composition and bounded experiments for sealed engine slot patches."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from functools import lru_cache
import hashlib
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from . import perf_predictor, post_cartesian_predictor, tactics_ledger as ledger, targets
from .redact import sanitize
from .release import digest_of


EXPERT_OFFLOAD = 'expert_offload'
SCREENING_CONTEXT_FIELDS = ('base_commit', 'pack_manifest_sha256', 'target_profile')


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
    matrix_identity: Mapping = field(default_factory=dict)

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


_DIMENSIONS = {'c': 'C', 'compute': 'C', 'd': 'D', 'data': 'D', 'r': 'R', 'runtime': 'R'}


def parse_dimension_shape(spec) -> dict[str, int]:
    """Normalize a C/D/R shape with three positive integer widths."""
    if isinstance(spec, str):
        match = re.fullmatch(r'\s*(?:([1-9][0-9]*)\s*[xX]\s*([1-9][0-9]*)\s*[xX]\s*([1-9][0-9]*)|'
                             r'([1-9][0-9]*)\s+([1-9][0-9]*)\s+([1-9][0-9]*))\s*', spec)
        if match:
            return dict(zip('CDR', map(int, filter(None, match.groups()))))
    elif isinstance(spec, Mapping):
        shape = {_DIMENSIONS.get(str(key).lower()): value for key, value in spec.items()}
        if len(spec) == 3 and shape.keys() == set('CDR') and all(
            type(width) is int and width > 0 for width in shape.values()
        ):
            return {key: shape[key] for key in 'CDR'}
    raise ValueError('dimension_shape must specify positive integer widths for C, D and R')


def _slot_dimension(slot):
    def prefix(value):
        return _DIMENSIONS.get(re.split(r'[:_.-]', value.lower(), maxsplit=1)[0])

    explicit = getattr(slot, 'dimension', None)
    if explicit is not None:
        if dimension := _DIMENSIONS.get(str(explicit).lower()):
            return dimension
        raise ValueError(f'Invalid dimension for slot {slot.name}: {explicit}')
    if slot.name == EXPERT_OFFLOAD:
        return 'D'
    if dimension := prefix(slot.name):
        return dimension
    dimensions = {prefix(trait) for option in slot.options for trait in option.cdr_traits} - {None}
    if len(dimensions) == 1:
        return dimensions.pop()
    raise ValueError(f'Slot {slot.name} needs an explicit C, D or R dimension')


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
    slots: Sequence[SlotSpec], *, dimension_shape: dict[str, int] | None = None,
    parent_winner: dict[str, str] | None = None, max_combos: int | None = None,
    tactics_ledger=None, predictor: Callable[[VariantCombo], float] | None = None,
    ranking_mode: str = 'per_dimension', cartesian_cap: int = 4096,
    include_stock_control: bool = True, telemetry_out: dict | None = None, fixed_controls=None,
    kernel_profile=None, kernel_profile_path=None, profile_bindings=None, release_store=None,
    model_fully_resident: bool | None = None, screened_out=None, screening_context=None,
    target_profile: str | None = None, quality_authority=None, tactic_history=None, base_commit=None, matrix_prediction=None,
) -> list[VariantCombo]:
    """Plan a bounded Cartesian wave from sealed options on the original source base.

    The parent maps slot names to option names and replaces stock as the control.
    Width-one dimensions keep their control selections. A winner-only request uses
    the exploration batch's default limit of 16 unless a limit is supplied.
    The ledger supplies negative rule rows. A predictor can score partial selections
    within a dimension, with larger scores preferred.
    A fully resident wave requires verified residency of all its packs on the target.
    """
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
    if dimension_shape is None:
        max_combos = 16 if max_combos is None else max_combos
        shape = dict.fromkeys('CDR', max_combos)
    else:
        shape = parse_dimension_shape(dimension_shape)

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
    dimensions = {key: [] for key in 'CDR'}
    for slot in ordered:
        if slot.name not in fixed_controls:
            dimensions[_slot_dimension(slot)].append(slot)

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
    if matrix_prediction is not None and ranking_mode != 'post_cartesian':
        raise ValueError('Statistical matrix prediction requires complete post-Cartesian choices')
    if ranking_mode not in ('per_dimension', 'post_cartesian'):
        raise ValueError(f'Unknown ranking_mode {ranking_mode!r}; expected per_dimension or post_cartesian')

    if ranking_mode == 'post_cartesian' or priority:
        # Profile-aware ranking compares candidates across dimensions before
        # spending the wave budget. The same bounded Cartesian guard applies.
        # Step A (Prune) -> Step B' (Bounded Cartesian Compose) -> Step C' (Joint Predictor & Top-N + Anchor)
        per_slot_opts = []
        for slot in ordered:
            dim = _slot_dimension(slot)
            if shape[dim] == 1 or slot.name in fixed_controls:
                per_slot_opts.append([(slot, baseline[slot.name])])
            else:
                per_slot_opts.append([(slot, opt) for opt in slot.options])
        raw_total = 1
        for group in per_slot_opts:
            raw_total *= max(len(group), 1)

        binding_affinity = (_kernel_priority(profile, profile_bindings, allow_fallback=False)
                            if history is not None and profile else None)

        def history_rank(combo, pack_id):
            affinity = priority(combo) if priority else 0.0
            if history is None:
                return affinity, None
            alignment = post_cartesian_predictor.bottleneck_alignment(combo, profile['bottleneck_class']) if profile else 0
            evidence = max(alignment, binding_affinity(combo)) if binding_affinity else 0.0
            return affinity + alignment, history.decision(combo.choices, pack_id, profile=profile, affinity=evidence)

        from itertools import islice
        if raw_total <= cartesian_cap and (not priority or ranking_mode == 'post_cartesian'):
            raw_iter = product(*per_slot_opts)
        else:
            # Strictly bounded guard: cap per-dimension soft width by cube root of cartesian_cap AND islice
            dim_cap = max(2, int(cartesian_cap ** (1.0 / 3.0)))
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
                soft_w = min(shape[key], dim_cap) if priority and ranking_mode == 'per_dimension' else (
                    min(max(shape[key], 2), dim_cap) if shape[key] > 1 else 1
                )
                pools.append(_dimension_pool(group, baseline, soft_w, fixed, future, rules, predictor,
                                             beam_priority if history is not None else priority))
            raw_iter = islice(
                (
                    tuple(sorted((*pinned, *(pair for dim_sel in sel for pair in dim_sel)), key=lambda p: p[0].name))
                    for sel in product(*pools)
                ),
                cartesian_cap,
            )

        admissible_combos = []
        memory_pruned_count = 0
        trait_pruned_count = 0
        ledger_rule_pruned_count = 0
        rejection_samples: list[dict] = []
        for sel in raw_iter:
            combo = VariantCombo(tuple(sorted(sel, key=lambda pair: pair[0].name)))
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
            inputs = _admissible_inputs(combo, rules)
            if inputs is None:
                ledger_rule_pruned_count += 1
                if len(rejection_samples) < 24:
                    rejection_samples.append({
                        'stage': 'tactics_ledger',
                        'choices': combo.choices,
                        'reason': 'blocked by tactics ledger rule',
                    })
                continue
            if not fits_resident_budget(inputs):
                memory_pruned_count += 1
                if len(rejection_samples) < 24:
                    rejection_samples.append({
                        'stage': 'memory_budget',
                        'choices': combo.choices,
                        'reason': f"pack size {inputs['pack'].get('size_gb')} GB exceeds resident budget {memory_budget} GB",
                    })
                continue
            admissible_combos.append((combo, inputs['pack'].get('id')))
        pruned_count = trait_pruned_count + ledger_rule_pruned_count

        anchor_choices = {name: opt.name for name, opt in baseline.items()}
        stock_choices = {name: 'stock' for name in options}
        anchor, candidates = None, []
        for combo, pack_id in admissible_combos:
            if combo.choices == anchor_choices:
                anchor = combo
            elif combo.choices == stock_choices and anchor_choices != stock_choices:
                stock_control = combo
            else:
                candidates.append((combo, pack_id))
        anchors = [anchor] if anchor is not None else []
        if stock_control is not None and (include_stock_control or not anchors):
            anchors.append(stock_control)

        scored = []
        history_pruned_count = revisited_count = 0
        for combo, pack_id in candidates:
            affinity, decision = history_rank(combo, pack_id)
            if decision == 'blocked':
                history_pruned_count += 1
                continue
            revisited_count += decision == 'revisited'
            if matrix_prediction is not None and matrix_prediction.attempted(
                combo, target_profile=target_profile, base_commit=base_commit,
            ):
                history_pruned_count += 1
                continue
            sc = float(predictor(combo)) if predictor is not None else 0.0
            scored.append((affinity, sc, combo))
        scored.sort(key=lambda item: (
            -item[0],
            -item[1] if math.isfinite(item[1]) else math.inf,
            sum(option is not baseline[slot.name] for slot, option in item[2].selections) if priority else 0,
            tuple(item[2].choices.items()),
        ))

        limit = max_combos if max_combos is not None else (shape['C'] * shape['D'] * shape['R'])
        selected = list(anchors[:limit])
        anchor_count = len(selected)
        budget = limit - anchor_count
        ranked = [combo for _, _, combo in scored]
        groups = {dim: tuple(slot.name for slot in group) for dim, group in dimensions.items()
                  if shape[dim] > 1 and any(len(slot.options) > 1 for slot in group)}

        def take(order):
            if history is None:
                return order[:budget]
            return post_cartesian_predictor.select_diverse(order, groups, budget)

        def choose(acquisition):
            if acquisition is None:
                return take(ranked)
            # Retain profile priority and the native order for equal learned scores.
            ordered_by_forecast = [combo for _, _, combo in sorted(
                scored, key=lambda item: (-item[0], -acquisition[tuple(item[2].choices.items())]),
            )]
            return take(ordered_by_forecast)

        prediction = None
        if matrix_prediction is not None:
            acquisition, prediction = matrix_prediction(
                anchors=selected, ranked=scored, choose=choose,
                target_profile=target_profile, base_commit=base_commit, budget=limit, slots=slots,
            )
        else:
            acquisition = None
        selected.extend(choose(acquisition))

        if telemetry_out is not None:
            score_by_choices = {
                tuple(sorted(c.choices.items())): (round(s, 4) if math.isfinite(s) else None)
                for _, s, c in scored
            }
            telemetry_out.update({
                'ranking_mode': ranking_mode,
                **({'prediction': prediction} if prediction is not None else {}),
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
                        'score': score_by_choices.get(tuple(sorted(c.choices.items()))),
                        'is_anchor': idx < anchor_count,
                    }
                    for idx, c in enumerate(selected)
                ],
                **(dict(history_pruned_count=history_pruned_count, memory_pruned_count=memory_pruned_count,
                        history_revisited_count=revisited_count) if history is not None else {}),
                'top_scored': [
                    {'choices': c.choices, 'score': round(s, 4) if math.isfinite(s) else None}
                    for _, s, c in scored[:12]
                ],
            })
        return selected

    pools = []
    for key, group in dimensions.items():
        future = set().union(*(traits for other, traits in varying_traits.items() if other != key))
        pools.append(_dimension_pool(group, baseline, shape[key], fixed, future, rules, predictor))

    batch = []
    for selections in product(*pools):
        combo = VariantCombo(tuple(sorted((*pinned, *(pair for dimension in selections for pair in dimension)),
                                          key=lambda pair: pair[0].name)))
        if _admissible_inputs(combo, rules) is not None:
            batch.append(combo)
            if len(batch) == max_combos:
                break
    if stock_control is not None and not any(combo.choices == stock_control.choices for combo in batch):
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
