"""Dynamic model, GGUF pack, and target discovery & registration for Cockpit (#442).

Allows operators to discover models from ``pack-catalog.json``, local GGUF directories,
and persisted operator registrations, inspect GGUF tensor metadata without loading full
weights, and resolve campaign ``model_id`` / ``pack_id`` / ``model_path`` dynamically at
execution time with zero code or systemd changes.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
try:
    import fcntl
except ImportError:
    fcntl = None
import json
import math
try:
    import msvcrt
except ImportError:
    msvcrt = None
import os
from pathlib import Path
import re
import struct
import threading
import time
from typing import Any, Iterable, Iterator, Mapping, Sequence

from .contract import atomic_json

MODEL_CATALOG_SCHEMA = 'factory.model-catalog/1'
MODEL_REGISTRY_SCHEMA = 'factory.model-registry/1'

GGUF_FILE_TYPE_MAP: dict[int, str] = {
    0: 'F32', 1: 'F16', 2: 'Q4_0', 3: 'Q4_1', 7: 'Q8_0', 8: 'Q5_0',
    9: 'Q5_1', 10: 'Q2_K', 11: 'Q3_K_S', 12: 'Q3_K_M', 13: 'Q3_K_L',
    14: 'Q4_K_S', 15: 'Q4_K_M', 16: 'Q5_K_S', 17: 'Q5_K_M', 18: 'Q6_K',
    19: 'IQ2_XXS', 20: 'IQ2_XS', 21: 'Q2_K_S', 22: 'IQ3_XS', 23: 'IQ3_XXS',
    24: 'IQ1_S', 25: 'IQ4_NL', 26: 'IQ3_S', 27: 'IQ3_M', 28: 'IQ2_S',
    29: 'IQ2_M', 30: 'IQ4_XS', 31: 'IQ1_M', 32: 'BF16', 36: 'TQ1_0',
    37: 'TQ2_0', 38: 'MXFP4', 39: 'NVFP4', 40: 'Q1_0', 41: 'Q2_0', 42: 'F8_E4M3',
}

GGML_TYPE_MAP: dict[int, str] = {
    0: 'F32', 1: 'F16', 2: 'Q4_0', 3: 'Q4_1', 6: 'Q5_0', 7: 'Q5_1',
    8: 'Q8_0', 9: 'Q8_1', 10: 'Q2_K', 11: 'Q3_K', 12: 'Q4_K', 13: 'Q5_K',
    14: 'Q6_K', 15: 'Q8_K', 16: 'IQ2_XXS', 17: 'IQ2_XS', 18: 'IQ3_XXS',
    19: 'IQ1_S', 20: 'IQ4_NL', 21: 'IQ3_S', 22: 'IQ2_S', 23: 'IQ4_XS',
    24: 'I8', 25: 'I16', 26: 'I32', 27: 'I64', 28: 'F64', 29: 'IQ1_M',
    30: 'BF16', 34: 'TQ1_0', 35: 'TQ2_0', 39: 'MXFP4', 40: 'NVFP4',
    41: 'Q1_0', 42: 'Q2_0', 43: 'F8_E4M3',
}

_UNQUANTIZED_GGML_TYPES = frozenset({'F32', 'F16', 'BF16', 'F64', 'I8', 'I16', 'I32', 'I64'})
_FLOAT_WEIGHT_GGML_TYPES = frozenset({'F16', 'BF16', 'F32'})
_NON_WEIGHT_TENSOR_TOKENS = (
    '_norm.weight',
    'norm.weight',
    '.bias',
    'ssm_conv1d',
    'shortconv.conv',
    'ffn_gate_inp',
)
_REGISTRY_LOCKS_GUARD = threading.Lock()
_REGISTRY_LOCKS: dict[Path, threading.Lock] = {}

SENSITIVE_TOKENS = (
    'token_embd', 'output', 'attn_', 'shortconv', 'ssm_', 'ffn_gate_inp', 'norm', 'rope',
)
MOE_EXPERT_TOKENS = ('ffn_gate_exps', 'ffn_up_exps', 'ffn_down_exps')
HYBRID_TOKENS = ('ssm_', 'shortconv', 'mamba')

SAFE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,160}$')
HF_REPO_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,96}/[A-Za-z0-9][A-Za-z0-9._-]{0,128}$')
QUANT_HINT_RE = re.compile(
    r'(IQ[1-4]_[A-Z0-9_]+|Q[2-8]_K(?:_[SML])?|Q[4-8]_0|MXFP4|FP16|BF16|F16|F32|BPW[0-9.]+)',
    re.IGNORECASE,
)

# Default physical target metadata used when enriching pack-catalog.json targets.
TARGET_DEFAULTS: dict[str, dict[str, Any]] = {
    'bluezone-sm89': {
        'target_profile': 'bluezone-sm89',
        'label': 'Bluezone sm_89 (2x RTX 4080 SUPER · 16 GiB/card)',
        'short_name': 'BLUEZONE sm_89',
        'hardware_id': 'hw/bluezone-sm89',
        'vram_cap_gb': 16.0,
        'peak_bandwidth_gbs': 736.0,
    },
    'spark-gb10': {
        'target_profile': 'spark-gb10',
        'label': 'DGX Spark GB10 (Blackwell · 108 GiB unified)',
        'short_name': 'SPARK GB10',
        'hardware_id': 'hw/dgx-spark',
        'vram_cap_gb': 108.0,
        'peak_bandwidth_gbs': 273.0,
    },
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def find_pack_catalog_path(explicit: str | Path | None = None) -> Path | None:
    """Locate ``pack-catalog.json`` across configured or standard ontology paths."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_path = os.environ.get('FACTORY_PACK_CATALOG_PATH', '').strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    root = _repo_root()
    candidates.extend([
        root / 'system-ontology' / 'compiler' / 'references' / 'pack-catalog.json',
        root / 'system-ontology' / 'skills' / 'compiler' / 'references' / 'pack-catalog.json',
    ])
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def default_registry_path(store_roots: Sequence[Path] | None = None) -> Path:
    env_path = os.environ.get('FACTORY_MODEL_REGISTRY_PATH', '').strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    if store_roots:
        return (Path(store_roots[0]).expanduser().resolve() / '.cockpit-models' / 'registry.json')
    return (Path.home() / '.jiuwenswarm' / 'factory-models-registry.json').resolve()


def default_model_search_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dirs = os.environ.get('FACTORY_MODELS_DIR', '').strip()
    if env_dirs:
        for chunk in env_dirs.split(os.pathsep):
            if chunk.strip():
                dirs.append(Path(chunk.strip()).expanduser())
    env_model = os.environ.get('FACTORY_BLUEZONE_MODEL', '').strip()
    if env_model:
        parent = Path(env_model).expanduser().parent
        if parent not in dirs:
            dirs.append(parent)
    home_models = Path.home() / 'models'
    if home_models not in dirs:
        dirs.append(home_models)
    return dirs


def _slug(text: str) -> str:
    cleaned = re.sub(r'[^a-z0-9._-]+', '-', (text or '').strip().lower()).strip('-')
    return cleaned or 'custom-model'


def _detect_quant_from_name(name: str) -> str:
    m = QUANT_HINT_RE.search(name or '')
    if not m:
        return 'unspecified'
    token = m.group(1).upper()
    return token


def _infer_architecture_from_name(name: str, *, is_moe: bool | None = None, is_hybrid: bool | None = None) -> str:
    low = (name or '').lower()
    if is_hybrid:
        return 'hybrid'
    if is_moe:
        return 'moe'
    if any(tok in low for tok in ('granite-4', 'lfm2', 'mamba', 'hybrid', 'jamba')):
        if any(tok in low for tok in ('a2b', 'a1b', 'moe', 'mixtral')):
            return 'hybrid-moe'
        return 'hybrid'
    if any(tok in low for tok in ('mimo', 'moe', 'a2b', 'a1b', 'mixtral', 'qwen3-30b-a3b', 'deepseek')):
        return 'moe'
    return 'dense'


def _estimate_vram_gb(size_gb: float | None, architecture: str) -> float | None:
    if size_gb is None or size_gb <= 0:
        return None
    # Weights + modest KV cache / CUDA scratch overhead (~1.12x)
    overhead = 1.15 if 'moe' in architecture else 1.12
    return round(size_gb * overhead, 2)


def _compatible_targets_for_vram(vram_gb: float | None, explicit: Sequence[str] | None = None) -> list[str]:
    if explicit:
        seen: list[str] = []
        for item in explicit:
            t = str(item).strip()
            if t and t not in seen:
                seen.append(t)
        if seen:
            return seen
    if vram_gb is None:
        return ['bluezone-sm89', 'spark-gb10']
    targets: list[str] = []
    if vram_gb <= 15.5:
        targets.append('bluezone-sm89')
    if vram_gb <= 108.0:
        targets.append('spark-gb10')
    return targets or ['spark-gb10']


def _parse_gguf_header_stdlib(path: Path) -> dict[str, Any]:
    """Read GGUF v2/v3 header metadata + tensor groups without loading full model weights."""
    size_bytes = path.stat().st_size
    groups = {'routed_moe_experts': 0, 'dense_ffn': 0, 'sensitive_core': 0, 'other': 0}
    expert_patterns: set[str] = set()
    hybrid_hits = 0
    kv_meta: dict[str, Any] = {}
    tensor_type_counts: dict[str, int] = {}
    quant_weight_elems: dict[str, int] = {}
    quant_weight_counts: dict[str, int] = {}
    float_weight_elems: dict[str, int] = {}
    float_weight_counts: dict[str, int] = {}

    with path.open('rb') as f:
        def _read_exact(n: int, label: str) -> bytes:
            raw = f.read(n)
            if len(raw) < n:
                raise ValueError(f'Truncated {label}: {path.name}')
            return raw

        magic = f.read(4)
        if magic != b'GGUF':
            raise ValueError(f'Not a valid GGUF binary (bad magic header): {path.name}')
        header = _read_exact(20, 'GGUF header')
        gguf_version, tensor_count, kv_count = struct.unpack('<IQQ', header)
        if gguf_version not in (2, 3):
            raise ValueError(f'Unsupported GGUF version {gguf_version} (expected 2 or 3): {path.name}')
        if kv_count > 100_000 or tensor_count > 100_000:
            raise ValueError(f'GGUF header counts exceed safety bound: {path.name}')

        def _read_str() -> str:
            n = struct.unpack('<Q', _read_exact(8, 'GGUF string length'))[0]
            if n > 1_000_000:
                raise ValueError('GGUF string length exceeds safety bound')
            return _read_exact(n, 'GGUF string').decode('utf-8', errors='replace')

        fixed_fmt = {
            0: '<B', 1: '<b', 2: '<H', 3: '<h', 4: '<I', 5: '<i',
            6: '<f', 7: '<?', 10: '<Q', 11: '<q', 12: '<d',
        }
        fixed_size = {
            0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8,
        }

        def _read_or_skip_val(vtype: int, keep: bool, depth: int = 0) -> Any:
            if depth > 4:
                raise ValueError('Nested GGUF metadata exceeds depth limit')
            if vtype in fixed_fmt:
                sz = fixed_size[vtype]
                if keep:
                    return struct.unpack(fixed_fmt[vtype], _read_exact(sz, 'GGUF metadata value'))[0]
                if f.tell() + sz > size_bytes:
                    raise ValueError(f'Truncated GGUF metadata value: {path.name}')
                f.seek(sz, 1)
                return None
            if vtype == 8:
                val = _read_str()
                return val if keep else None
            if vtype == 9:
                elem_type, arr_len = struct.unpack('<IQ', _read_exact(12, 'GGUF array header'))
                if elem_type in fixed_size:
                    byte_span = fixed_size[elem_type] * arr_len
                    if arr_len > 10_000_000 or f.tell() + byte_span > size_bytes:
                        raise ValueError(f'Truncated or oversize GGUF array: {path.name}')
                    f.seek(byte_span, 1)
                else:
                    if arr_len > 2_000_000:
                        raise ValueError('GGUF array length exceeds safety bound')
                    for _ in range(arr_len):
                        _read_or_skip_val(elem_type, False, depth + 1)
                return None
            raise ValueError(f'Unsupported GGUF metadata type: {vtype}')

        interesting_suffixes = (
            'general.architecture',
            'general.name',
            'general.file_type',
            '.expert_count',
            '.expert_used_count',
            '.block_count',
            '.context_length',
        )
        for _ in range(kv_count):
            key = _read_str()
            vtype = struct.unpack('<I', _read_exact(4, 'GGUF metadata type'))[0]
            keep = key in interesting_suffixes or any(key.endswith(suf) for suf in interesting_suffixes)
            val = _read_or_skip_val(vtype, keep)
            if keep and val is not None:
                kv_meta[key] = val

        for _ in range(tensor_count):
            tname = _read_str()
            ndims = struct.unpack('<I', _read_exact(4, 'GGUF tensor header'))[0]
            if not (1 <= ndims <= 8):
                raise ValueError(f'Invalid GGUF tensor dimensions ({ndims}): {path.name}')
            dims = struct.unpack(f'<{ndims}Q', _read_exact(8 * ndims, 'GGUF tensor dimensions'))
            ggml_type, _offset = struct.unpack('<IQ', _read_exact(12, 'GGUF tensor type/offset'))

            type_name = GGML_TYPE_MAP.get(ggml_type)
            type_label = type_name or f'TYPE_{ggml_type}'
            tensor_type_counts[type_label] = tensor_type_counts.get(type_label, 0) + 1
            if type_name is not None:
                elem_count = math.prod(dims)
                if elem_count <= 0:
                    elem_count = 1
                if type_name not in _UNQUANTIZED_GGML_TYPES:
                    quant_weight_elems[type_name] = quant_weight_elems.get(type_name, 0) + elem_count
                    quant_weight_counts[type_name] = quant_weight_counts.get(type_name, 0) + 1
                elif (
                    type_name in _FLOAT_WEIGHT_GGML_TYPES
                    and ndims >= 2
                    and not any(tok in tname for tok in _NON_WEIGHT_TENSOR_TOKENS)
                ):
                    float_weight_elems[type_name] = float_weight_elems.get(type_name, 0) + elem_count
                    float_weight_counts[type_name] = float_weight_counts.get(type_name, 0) + 1

            if any(tok in tname for tok in HYBRID_TOKENS):
                hybrid_hits += 1
            if any(tok in tname for tok in MOE_EXPERT_TOKENS):
                groups['routed_moe_experts'] += 1
                for tok in MOE_EXPERT_TOKENS:
                    if tok in tname:
                        expert_patterns.add(tok)
            elif any(tok in tname for tok in SENSITIVE_TOKENS):
                groups['sensitive_core'] += 1
            elif 'ffn_' in tname:
                groups['dense_ffn'] += 1
            else:
                groups['other'] += 1

    raw_ftype = kv_meta.get('general.file_type')
    file_type_id = raw_ftype if isinstance(raw_ftype, int) and not isinstance(raw_ftype, bool) else None
    if file_type_id is not None and file_type_id in GGUF_FILE_TYPE_MAP:
        detected_quant = GGUF_FILE_TYPE_MAP[file_type_id]
        quant_source = 'general.file_type'
    elif quant_weight_elems:
        detected_quant = max(
            quant_weight_elems,
            key=lambda t: (quant_weight_elems[t], quant_weight_counts[t], t),
        )
        quant_source = 'tensor_ggml_type'
    elif float_weight_elems:
        detected_quant = max(
            float_weight_elems,
            key=lambda t: (float_weight_elems[t], float_weight_counts[t], t),
        )
        quant_source = 'tensor_ggml_type'
    else:
        detected_quant = _detect_quant_from_name(path.name)
        quant_source = 'filename' if detected_quant != 'unspecified' else 'unspecified'

    expert_count = next((int(v) for k, v in kv_meta.items() if k.endswith('.expert_count') and isinstance(v, int)), 0)
    is_moe = groups['routed_moe_experts'] > 0 or expert_count > 1
    is_hybrid = hybrid_hits > 0 or 'hybrid' in str(kv_meta.get('general.architecture', '')).lower()
    if is_hybrid and is_moe:
        arch_class = 'hybrid-moe'
    elif is_hybrid:
        arch_class = 'hybrid'
    elif is_moe:
        arch_class = 'moe'
    else:
        arch_class = 'dense'

    size_gb = round(size_bytes / (1024**3), 3)
    return {
        'path': str(path),
        'size_bytes': size_bytes,
        'size_gb': size_gb,
        'gguf_version': gguf_version,
        'tensor_count': tensor_count,
        'gguf_architecture': kv_meta.get('general.architecture'),
        'gguf_name': kv_meta.get('general.name'),
        'file_type_id': file_type_id,
        'expert_count': expert_count or None,
        'is_moe': is_moe,
        'is_hybrid': is_hybrid,
        'architecture': arch_class,
        'expert_patterns': sorted(expert_patterns),
        'groups': groups,
        'tensor_type_counts': dict(sorted(tensor_type_counts.items())),
        'detected_quant': detected_quant,
        'quant_source': quant_source,
        'estimated_vram_gb': _estimate_vram_gb(size_gb, arch_class),
    }


def inspect_gguf_metadata(gguf_path: str | Path) -> dict[str, Any]:
    """Inspect GGUF tensor groups and header metadata.

    Delegates to ``quant_cc_builder.inspect_gguf_tensor_groups`` when available
    (PR #437 forward-compatibility) and enriches with stdlib header KV metadata.
    """
    path = Path(gguf_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f'GGUF file not found: {path}')
    if path.suffix.lower() != '.gguf':
        raise ValueError(f'Expected a .gguf model file: {path.name}')

    # Validate magic + parse KV metadata via stdlib parser
    meta = _parse_gguf_header_stdlib(path)

    # Delegate to quant_cc_builder.inspect_gguf_tensor_groups when available
    try:
        from . import quant_cc_builder  # type: ignore[attr-defined]
        if hasattr(quant_cc_builder, 'inspect_gguf_tensor_groups'):
            qcb = quant_cc_builder.inspect_gguf_tensor_groups(path)
            if isinstance(qcb, dict):
                if isinstance(qcb.get('groups'), dict):
                    meta['groups'] = qcb['groups']
                if isinstance(qcb.get('expert_patterns'), list):
                    meta['expert_patterns'] = qcb['expert_patterns']
                if isinstance(qcb.get('is_moe'), bool):
                    meta['is_moe'] = meta['is_moe'] or qcb['is_moe']
                meta['inspector'] = 'quant_cc_builder.inspect_gguf_tensor_groups'
    except ImportError:
        meta['inspector'] = 'model_catalog.gguf_header_parser'
    meta.setdefault('inspector', 'model_catalog.gguf_header_parser')
    return meta


def _registry_thread_lock(dest: Path) -> threading.Lock:
    key = dest.expanduser().resolve()
    with _REGISTRY_LOCKS_GUARD:
        lock = _REGISTRY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REGISTRY_LOCKS[key] = lock
        return lock


@contextmanager
def _registry_file_lock(dest: Path, *, timeout_s: float = 30.0) -> Iterator[None]:
    resolved = dest.expanduser().resolve()
    lock_path = resolved.with_name(f'{resolved.name}.lock')
    with _registry_thread_lock(resolved):
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        locked = False
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            elif msvcrt is not None:
                deadline = time.monotonic() + timeout_s
                delay = 0.002
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f'Timed out waiting for model registry lock: {lock_path}') from None
                        time.sleep(delay)
                        delay = min(delay * 1.5, 0.05)
            yield
        finally:
            try:
                if locked:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)


def _load_registry_unlocked(registry_path: Path) -> list[dict[str, Any]]:
    if not registry_path.is_file():
        return []
    try:
        raw = json.loads(registry_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict) and isinstance(raw.get('entries'), list):
        return [dict(item) for item in raw['entries'] if isinstance(item, dict)]
    return []


def _load_registry(registry_path: Path) -> list[dict[str, Any]]:
    with _registry_thread_lock(registry_path):
        return _load_registry_unlocked(registry_path)


def _write_registry_atomic(dest: Path, payload: Mapping[str, Any]) -> None:
    for attempt in range(8):
        try:
            atomic_json(dest, payload)
            return
        except PermissionError:
            if os.name != 'nt' or attempt == 7:
                raise
            time.sleep(0.01 * (attempt + 1))


def register_model_entry(
    payload: Mapping[str, Any],
    *,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Validate and persist a new local GGUF or Hugging Face model registration."""
    if not isinstance(payload, Mapping):
        raise ValueError('Registration payload must be a JSON object')

    local_path_raw = str(payload.get('local_path') or '').strip()
    hf_repo_raw = str(payload.get('hf_repo') or '').strip()
    if not local_path_raw and not hf_repo_raw:
        raise ValueError('Provide either a local_path (.gguf) or hf_repo (org/repo)')

    gguf_info: dict[str, Any] | None = None
    resolved_local: str | None = None
    if local_path_raw:
        try:
            gguf_info = inspect_gguf_metadata(local_path_raw)
        except FileNotFoundError as exc:
            raise ValueError(str(exc)) from None
        resolved_local = gguf_info['path']

    if hf_repo_raw and not HF_REPO_RE.fullmatch(hf_repo_raw):
        raise ValueError('Invalid hf_repo format; expected owner/model-name')

    inferred_name = (
        str(payload.get('label') or '').strip()
        or (gguf_info.get('gguf_name') if gguf_info else None)
        or (Path(resolved_local).stem if resolved_local else None)
        or hf_repo_raw.split('/')[-1]
    )
    model_id_raw = str(payload.get('model_id') or '').strip()
    model_id = model_id_raw or f'model/{_slug(inferred_name)}'
    if not SAFE_ID_RE.fullmatch(model_id):
        raise ValueError('Invalid model_id')

    quant = (
        str(payload.get('quant') or '').strip()
        or (gguf_info.get('detected_quant') if gguf_info else None)
        or 'unspecified'
    )
    pack_id_raw = str(payload.get('pack_id') or '').strip()
    pack_id = pack_id_raw or _slug(f"{inferred_name}-{quant}" if quant != 'unspecified' else inferred_name)
    if not SAFE_ID_RE.fullmatch(pack_id):
        raise ValueError('Invalid pack_id')

    arch_override = str(payload.get('architecture') or '').strip().lower()
    architecture = (
        arch_override
        if arch_override in {'dense', 'moe', 'hybrid', 'hybrid-moe'}
        else (
            gguf_info['architecture']
            if gguf_info
            else _infer_architecture_from_name(inferred_name)
        )
    )

    vram_override = payload.get('vram_gb')
    if isinstance(vram_override, (int, float)) and float(vram_override) > 0:
        vram_gb: float | None = round(float(vram_override), 2)
    elif gguf_info and gguf_info.get('estimated_vram_gb') is not None:
        vram_gb = float(gguf_info['estimated_vram_gb'])
    else:
        vram_gb = None

    raw_targets = payload.get('compatible_targets')
    explicit_targets = raw_targets if isinstance(raw_targets, list) else None
    compatible_targets = _compatible_targets_for_vram(vram_gb, explicit_targets)

    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    entry: dict[str, Any] = {
        'model_id': model_id,
        'pack_id': pack_id,
        'label': str(inferred_name),
        'architecture': architecture,
        'quant': quant,
        'vram_gb': vram_gb,
        'size_gb': gguf_info.get('size_gb') if gguf_info else None,
        'size_bytes': gguf_info.get('size_bytes') if gguf_info else None,
        'local_path': resolved_local,
        'hf_repo': hf_repo_raw or None,
        'compatible_targets': compatible_targets,
        'source': 'registered_gguf' if resolved_local else 'registered_hf',
        'verification_status': 'local_gguf_verified' if resolved_local else 'registered_hf',
        'gguf_inspection': gguf_info,
        'registered_at_iso': now_iso,
    }

    dest = (registry_path or default_registry_path()).expanduser().resolve()
    with _registry_file_lock(dest):
        existing = _load_registry_unlocked(dest)
        updated = [
            row for row in existing
            if not (row.get('model_id') == model_id and row.get('pack_id') == pack_id)
        ]
        updated.append(entry)
        _write_registry_atomic(dest, {
            'schema': MODEL_REGISTRY_SCHEMA,
            'updated_at_iso': now_iso,
            'entries': updated,
        })
    return entry


def _discover_local_gguf_files(search_dirs: Iterable[Path], *, max_files: int = 40) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for base in search_dirs:
        if not base.is_dir():
            continue
        try:
            candidates = sorted(base.rglob('*.gguf'))
        except OSError:
            continue
        for path in candidates:
            if len(discovered) >= max_files:
                return discovered
            try:
                resolved = str(path.resolve())
            except OSError:
                continue
            if resolved in seen_paths or not path.is_file():
                continue
            seen_paths.add(resolved)
            try:
                info = inspect_gguf_metadata(path)
            except (OSError, ValueError):
                continue
            discovered.append(info)
    return discovered


def _canonical_model_key(pack: Mapping[str, Any], pack_id: str) -> tuple[str, str]:
    raw_mid = str(pack.get('model_id') or '').strip()
    label = str(pack.get('label') or pack_id).strip()
    if raw_mid:
        # Collapse quant-specific model_ids (e.g. model/granite-4.0-h-tiny-q2-k -> model/granite-4.0-h-tiny)
        base_mid = re.sub(r'-(?:q[2-8][-_]k(?:[-_][sml])?|iq[1-4][-_]xs|uniform[-_]iq2[-_]xs|mxfp4|bpw25)$', '', raw_mid, flags=re.IGNORECASE)
        base_label = re.sub(r'\s+(?:Uniform\s+IQ2_XS|Headroom.*|BPW[0-9.]+|Q[2-8]_K(?:_[SML])?|IQ[1-4]_[A-Z0-9_]+)$', '', label, flags=re.IGNORECASE).strip()
        return base_mid, base_label or label
    low = label.lower()
    if 'mimo' in low:
        return 'model/mimo-v2.6-flash-mopd', 'MiMo-V2.6-Flash-MOPD'
    if 'granite' in low:
        return 'model/granite-4.0-h-tiny', 'IBM Granite-4.0-H-Tiny'
    if 'lfm2.5' in low or 'lfm2' in low:
        return 'model/lfm2.5-24b-a2b', 'LiquidAI LFM2.5-24B-A2B'
    return f'model/{_slug(pack_id)}', label


def build_model_catalog(
    *,
    catalog_path: str | Path | None = None,
    registry_path: Path | None = None,
    search_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Build the unified Cockpit model & target catalog (zero code changes onboarding)."""
    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    resolved_catalog = find_pack_catalog_path(catalog_path)
    resolved_registry = registry_path or default_registry_path()
    scan_dirs = list(search_dirs) if search_dirs is not None else default_model_search_dirs()

    targets_by_id: dict[str, dict[str, Any]] = {
        tid: dict(meta) for tid, meta in TARGET_DEFAULTS.items()
    }
    models_by_id: dict[str, dict[str, Any]] = {}

    def _ensure_model(
        model_id: str,
        label: str,
        *,
        architecture: str,
        source: str,
        hf_repo: str | None = None,
    ) -> dict[str, Any]:
        existing = models_by_id.get(model_id)
        if existing is None:
            existing = {
                'model_id': model_id,
                'label': label,
                'architecture': architecture,
                'source': source,
                'hf_repo': hf_repo,
                'vram_gb': None,
                'compatible_targets': [],
                'packs': [],
            }
            models_by_id[model_id] = existing
        else:
            if hf_repo and not existing.get('hf_repo'):
                existing['hf_repo'] = hf_repo
            if existing['architecture'] == 'dense' and architecture != 'dense':
                existing['architecture'] = architecture
            elif existing['architecture'] in {'hybrid', 'moe'} and architecture == 'hybrid-moe':
                existing['architecture'] = 'hybrid-moe'
        return existing

    def _add_pack(model_entry: dict[str, Any], pack_entry: dict[str, Any]) -> None:
        # Deduplicate by pack_id + target_profile (prefer richer local_path / registered info)
        for idx, prev in enumerate(model_entry['packs']):
            if prev['pack_id'] == pack_entry['pack_id'] and prev.get('target_profile') == pack_entry.get('target_profile'):
                merged = {**prev, **{k: v for k, v in pack_entry.items() if v is not None}}
                model_entry['packs'][idx] = merged
                break
        else:
            model_entry['packs'].append(pack_entry)

        for target_id in pack_entry.get('compatible_targets') or ():
            if target_id not in model_entry['compatible_targets']:
                model_entry['compatible_targets'].append(target_id)
        # Prefer the representative Q4_K_M or primary staged pack VRAM footprint rather than a tiny min
        vram_candidates = [
            p for p in model_entry['packs']
            if isinstance(p.get('vram_gb'), (int, float)) and float(p['vram_gb']) > 0
        ]
        if vram_candidates:
            q4 = [p for p in vram_candidates if str(p.get('quant') or '').upper() == 'Q4_K_M']
            chosen_pool = q4 or vram_candidates
            model_entry['vram_gb'] = round(max(float(p['vram_gb']) for p in chosen_pool), 2)

    # 1. Load system-ontology pack-catalog.json
    if resolved_catalog is not None:
        try:
            raw_cat = json.loads(resolved_catalog.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raw_cat = {}
        raw_targets = raw_cat.get('targets') if isinstance(raw_cat, dict) else {}
        if isinstance(raw_targets, dict):
            for tid, tinfo in raw_targets.items():
                if not isinstance(tinfo, dict):
                    continue
                tp = str(tinfo.get('target_profile') or tid)
                base_t = dict(targets_by_id.get(tp) or {
                    'target_profile': tp,
                    'label': tp,
                    'short_name': tp.upper(),
                    'hardware_id': tinfo.get('hardware_id') or f'hw/{tp}',
                    'vram_cap_gb': None,
                    'peak_bandwidth_gbs': None,
                })
                base_t['physical_target'] = tinfo.get('physical_target') or tp
                base_t['hardware_id'] = tinfo.get('hardware_id') or base_t.get('hardware_id')
                base_t['aliases'] = list(tinfo.get('aliases') or [])
                targets_by_id[tp] = base_t

                packs = tinfo.get('packs') if isinstance(tinfo.get('packs'), dict) else {}
                for pid, pinfo in packs.items():
                    if not isinstance(pinfo, dict):
                        continue
                    mid, mlabel = _canonical_model_key(pinfo, pid)
                    arch = _infer_architecture_from_name(f'{mid} {mlabel}')
                    total_bytes = pinfo.get('total_bytes')
                    size_gb = round(float(total_bytes) / (1024**3), 2) if isinstance(total_bytes, (int, float)) and total_bytes > 0 else None
                    vram_gb = _estimate_vram_gb(size_gb, arch)
                    model_entry = _ensure_model(mid, mlabel, architecture=arch, source='pack_catalog')
                    manifest_files = [
                        str(f.get('name'))
                        for f in ((pinfo.get('manifest') or {}).get('files') or [])
                        if isinstance(f, dict) and f.get('name')
                    ]
                    _add_pack(model_entry, {
                        'pack_id': str(pinfo.get('pack_id') or pid),
                        'label': str(pinfo.get('label') or pid),
                        'quant': str(pinfo.get('quant') or 'unspecified'),
                        'target_profile': tp,
                        'compatible_targets': [tp],
                        'size_gb': size_gb,
                        'vram_gb': vram_gb,
                        'verification_status': str(pinfo.get('verification_status') or 'unverified'),
                        'local_path': None,
                        'staged_locally': False,
                        'filename': manifest_files[0] if manifest_files else None,
                        'manifest_files': manifest_files,
                        'source': 'pack_catalog',
                    })

    # 2. Discover local GGUF files on host/Lab (group multi-shard *-00001-of-00002.gguf cleanly)
    shard_re = re.compile(r'-\d{5}-of-\d{5}$', re.IGNORECASE)
    local_ggufs = _discover_local_gguf_files(scan_dirs)
    grouped_ggufs: dict[str, list[dict[str, Any]]] = {}
    for info in local_ggufs:
        stem_no_shard = shard_re.sub('', Path(info['path']).stem)
        group_key = f"{Path(info['path']).parent}::{stem_no_shard.lower()}"
        grouped_ggufs.setdefault(group_key, []).append(info)

    for shard_infos in grouped_ggufs.values():
        shard_infos.sort(key=lambda item: Path(item['path']).name)
        info = shard_infos[0]
        fname = Path(info['path']).name
        stem = shard_re.sub('', Path(info['path']).stem)
        display = str(info.get('gguf_name') or stem)
        mid = f'model/{_slug(re.sub(r"[-_](?:QAD[-_])?(?:IQ[1-4]_[A-Z0-9_]+|Q[2-8]_K(?:_[SML])?|Q[4-8]_0|MXFP4|F16)$", "", stem, flags=re.IGNORECASE))}'
        # Attach to an existing catalog model ONLY when exact model family matches (never lump 350M draft models!)
        low_stem = stem.lower()
        is_draft = bool(re.search(r'(?:^|[-_])(?:350m|draft)(?:$|[-_])', low_stem))
        if not is_draft:
            if 'granite' in low_stem and 'tiny' in low_stem and 'model/granite-4.0-h-tiny' in models_by_id:
                mid = 'model/granite-4.0-h-tiny'
                display = models_by_id[mid]['label']
            elif ('lfm2.5-24b' in low_stem or 'lfm2_5_24b' in low_stem) and 'model/lfm2.5-24b-a2b' in models_by_id:
                mid = 'model/lfm2.5-24b-a2b'
                display = models_by_id[mid]['label']
            elif 'mimo' in low_stem and 'model/mimo-v2.6-flash-mopd' in models_by_id:
                mid = 'model/mimo-v2.6-flash-mopd'
                display = models_by_id[mid]['label']

        arch = str(info.get('architecture') or 'dense')
        total_size_gb = round(sum(float(s.get('size_gb') or 0.0) for s in shard_infos), 3)
        vram_gb = _estimate_vram_gb(total_size_gb, arch) if total_size_gb > 0 else info.get('estimated_vram_gb')
        compat = _compatible_targets_for_vram(vram_gb)
        model_entry = _ensure_model(mid, display, architecture=arch, source='local_gguf')
        _add_pack(model_entry, {
            'pack_id': _slug(stem),
            'label': fname if len(shard_infos) == 1 else f'{stem} ({len(shard_infos)} shards)',
            'quant': str(info.get('detected_quant') or 'unspecified'),
            'target_profile': compat[0],
            'compatible_targets': compat,
            'size_gb': total_size_gb,
            'vram_gb': vram_gb,
            'verification_status': 'local_gguf_verified',
            'local_path': info['path'],
            'staged_locally': True,
            'filename': fname,
            'manifest_files': [Path(s['path']).name for s in shard_infos],
            'gguf_inspection': info,
            'source': 'local_gguf',
        })

    # 3. Merge persisted operator registrations from registry.json
    for reg in _load_registry(resolved_registry):
        mid = str(reg.get('model_id') or '').strip()
        if not mid:
            continue
        label = str(reg.get('label') or mid)
        arch = str(reg.get('architecture') or 'dense')
        compat = list(reg.get('compatible_targets') or _compatible_targets_for_vram(reg.get('vram_gb')))
        model_entry = _ensure_model(
            mid,
            label,
            architecture=arch,
            source=str(reg.get('source') or 'registered_gguf'),
            hf_repo=reg.get('hf_repo'),
        )
        _add_pack(model_entry, {
            'pack_id': str(reg.get('pack_id') or _slug(label)),
            'label': label,
            'quant': str(reg.get('quant') or 'unspecified'),
            'target_profile': compat[0] if compat else 'bluezone-sm89',
            'compatible_targets': compat,
            'size_gb': reg.get('size_gb'),
            'vram_gb': reg.get('vram_gb'),
            'verification_status': str(reg.get('verification_status') or 'registered'),
            'local_path': reg.get('local_path'),
            'staged_locally': bool(reg.get('local_path') and Path(str(reg['local_path'])).is_file()),
            'filename': Path(str(reg['local_path'])).name if reg.get('local_path') else None,
            'hf_repo': reg.get('hf_repo'),
            'gguf_inspection': reg.get('gguf_inspection'),
            'source': str(reg.get('source') or 'registered_gguf'),
        })

    env_default_model = os.environ.get('FACTORY_BLUEZONE_MODEL')
    env_default_resolved = str(Path(env_default_model).expanduser().resolve()) if env_default_model else ''
    for m in models_by_id.values():
        m['packs'].sort(
            key=lambda p: (
                0 if (env_default_resolved and p.get('local_path') and str(Path(str(p['local_path'])).expanduser().resolve()) == env_default_resolved) else 1,
                0 if p.get('staged_locally') and p.get('local_path') else 1,
                0 if str(p.get('source', '')).startswith('registered') else (1 if p.get('source') == 'local_gguf' else 2),
                str(p.get('pack_id') or '').lower(),
            )
        )

    primary_rank = {
        'model/granite-4.0-h-tiny': 0,
        'model/lfm2.5-24b-a2b': 1,
        'model/mimo-v2.6-flash-mopd': 2,
    }

    def _model_sort_key(m: dict[str, Any]) -> tuple[int, int, str]:
        mid = str(m.get('model_id') or '').lower()
        label = str(m.get('label') or mid).lower()
        is_tiny_smoke = bool(re.search(r'(?:^|[-_/\s])(?:350m|draft|stories260k)(?:$|[-_/\s])', f'{mid} {label}'))
        has_env_default = bool(
            env_default_resolved
            and any(
                p.get('local_path') and str(Path(str(p['local_path'])).expanduser().resolve()) == env_default_resolved
                for p in (m.get('packs') or [])
            )
        )
        has_staged = any(bool(p.get('staged_locally') and p.get('local_path')) for p in (m.get('packs') or []))
        if has_env_default and not is_tiny_smoke:
            tier = 0
        elif mid in primary_rank:
            tier = 1
        elif str(m.get('source', '')).startswith('registered') and not is_tiny_smoke:
            tier = 2
        elif has_staged and not is_tiny_smoke:
            tier = 3
        elif not is_tiny_smoke:
            tier = 4
        else:
            tier = 5
        return (tier, primary_rank.get(mid, 99), label)

    models_list = sorted(models_by_id.values(), key=_model_sort_key)

    return {
        'schema': MODEL_CATALOG_SCHEMA,
        'generated_at_iso': now_iso,
        'pack_catalog_path': str(resolved_catalog) if resolved_catalog else None,
        'registry_path': str(resolved_registry),
        'targets': list(targets_by_id.values()),
        'models': models_list,
    }


def _inspect_quant_or_name(path: Path) -> str:
    if path.is_file() and path.suffix.lower() == '.gguf':
        try:
            detected = str(inspect_gguf_metadata(path).get('detected_quant') or '').strip()
            if detected and detected != 'unspecified':
                return detected
        except (OSError, ValueError):
            pass
    return _detect_quant_from_name(path.name)


def resolve_model_pack_path(
    *,
    model_id: str | None = None,
    pack_id: str | None = None,
    model_path: str | None = None,
    weight_quant: str | None = None,
    target_profile: str | None = None,
    catalog_path: str | Path | None = None,
    registry_path: Path | None = None,
    search_dirs: Sequence[Path] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Dynamically resolve a campaign's selected model/pack to a local GGUF file path.

    Priority:
      1. Explicit ``model_path`` pointing to a valid ``.gguf`` file on disk.
      2. Registered or discovered pack in ``build_model_catalog()`` matching ``pack_id`` / ``model_id``
         (and optional ``weight_quant`` / ``target_profile``) with an existing ``local_path``.
      3. Backward-compatible fallback to ``FACTORY_BLUEZONE_MODEL`` / default Granite path ONLY
         when no explicit ``model_id`` / ``pack_id`` / ``model_path`` was requested.
    """
    explicit_quant = None if (weight_quant or '').strip().lower() in {'', 'auto'} else str(weight_quant).strip()
    if model_path:
        p = Path(model_path).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f'Requested model_path does not exist: {p}')
        return p, {
            'model_id': model_id or f'model/{_slug(p.stem)}',
            'pack_id': pack_id or _slug(p.stem),
            'quant': explicit_quant or _inspect_quant_or_name(p),
            'source': 'explicit_model_path',
        }

    requested = bool((model_id or '').strip() or (pack_id or '').strip())
    if requested or weight_quant:
        catalog = build_model_catalog(
            catalog_path=catalog_path,
            registry_path=registry_path,
            search_dirs=search_dirs,
        )
        want_mid = (model_id or '').strip().lower()
        want_pid = (pack_id or '').strip().lower()
        want_quant = (weight_quant or '').strip().lower()
        want_target = (target_profile or '').strip().lower()

        literal_candidates: list[tuple[int, Path, dict[str, Any]]] = []
        substring_candidates: list[tuple[int, Path, dict[str, Any]]] = []
        fallback_candidates: list[tuple[int, Path, dict[str, Any]]] = []
        inferred_quant = '' if want_quant in {'', 'auto'} else want_quant
        has_exact_model = bool(
            want_mid and any(
                want_mid in {str(m.get('model_id') or '').lower(), str(m.get('label') or '').lower()}
                for m in (catalog.get('models') or [])
            )
        )
        for model in catalog.get('models') or []:
            m_id = str(model.get('model_id') or '').lower()
            m_label = str(model.get('label') or '').lower()
            exact_model = bool(want_mid and want_mid in {m_id, m_label})
            if has_exact_model and not exact_model:
                continue
            model_matches = (not want_mid) or exact_model or (want_mid in m_id or want_mid in m_label)
            if want_pid and not inferred_quant and exact_model:
                for pack in model.get('packs') or []:
                    if str(pack.get('pack_id') or '').lower() == want_pid and pack.get('quant'):
                        inferred_quant = str(pack.get('quant')).strip().lower()
                        break
            if not model_matches and not want_pid:
                continue
            for pack in model.get('packs') or []:
                lp = pack.get('local_path')
                if not lp:
                    continue
                p = Path(lp).expanduser().resolve()
                if not p.is_file():
                    continue
                p_id = str(pack.get('pack_id') or '').lower()
                raw_pack_quant = str(pack.get('quant') or '').strip()
                resolved_pack_quant = (
                    raw_pack_quant
                    if raw_pack_quant and raw_pack_quant.lower() != 'unspecified'
                    else _inspect_quant_or_name(p)
                )
                p_quant = resolved_pack_quant.lower()
                literal_pid = bool(want_pid and p_id == want_pid)
                substr_pid = bool(want_pid and not literal_pid and want_pid in p_id)
                quant_fallback = bool(
                    want_pid and not literal_pid and not substr_pid and exact_model
                    and inferred_quant and inferred_quant != 'auto'
                    and p_quant == inferred_quant
                )
                if want_pid and not (literal_pid or substr_pid or quant_fallback):
                    continue
                if want_quant and want_quant != 'auto' and want_quant != p_quant and want_quant not in p.name.lower():
                    continue
                score = 0
                if literal_pid:
                    score += 100
                elif substr_pid:
                    score += 80
                if want_mid and m_id == want_mid:
                    score += 60
                if inferred_quant and p_quant == inferred_quant:
                    score += 40
                if want_target and want_target in [t.lower() for t in (pack.get('compatible_targets') or [])]:
                    score += 20
                if str(pack.get('source', '')).startswith('registered'):
                    score += 10
                entry = (score, p, {
                    'model_id': model.get('model_id'),
                    'pack_id': pack.get('pack_id'),
                    'quant': resolved_pack_quant,
                    'source': pack.get('source') or 'catalog',
                })
                if literal_pid:
                    literal_candidates.append(entry)
                elif substr_pid:
                    substring_candidates.append(entry)
                elif quant_fallback:
                    fallback_candidates.append(entry)
                else:
                    literal_candidates.append(entry)

        candidates = literal_candidates or substring_candidates or fallback_candidates

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            _, best_path, best_meta = candidates[0]
            return best_path, best_meta

        if requested:
            raise ValueError(
                f"No staged local GGUF found for model_id={model_id!r} pack_id={pack_id!r}"
                f"{f' quant={weight_quant!r}' if weight_quant else ''}. "
                'Register a local GGUF path in Cockpit or stage the pack under FACTORY_MODELS_DIR.'
            )

    # Default backward-compatible fallback when caller did not pin model_id/pack_id
    fallback = Path(
        os.environ.get('FACTORY_BLUEZONE_MODEL')
        or (Path.home() / 'models' / 'granite-4.0-h-tiny' / 'granite-4.0-h-tiny-Q2_K.gguf')
    ).expanduser().resolve()
    return fallback, {
        'model_id': 'model/granite-4.0-h-tiny',
        'pack_id': _slug(fallback.stem),
        'quant': explicit_quant or _inspect_quant_or_name(fallback),
        'source': 'env_default',
    }
