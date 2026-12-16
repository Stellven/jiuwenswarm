"""Reusable mixed-precision Quantization CC helper for automated CDR Data (D) slot synthesis.

Inspects a GGUF model's tensor composition (separating routed MoE experts and dense FFN
blocks from sensitive attention / shortconv / SSM / router / embedding layers), proposes
VRAM-budgeted mixed-precision ``llama-quantize --tensor-type`` recipes, builds & screens
candidate packs, and exports passing packs as sealed ``variant_matrix.SlotOption`` objects.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import struct
import subprocess
from typing import Any, Mapping, Sequence

from .variant_matrix import SlotOption


SENSITIVE_TOKENS = (
    'token_embd', 'output', 'attn_', 'shortconv', 'ssm_', 'ffn_gate_inp', 'norm', 'rope',
)
MOE_EXPERT_TOKENS = ('ffn_gate_exps', 'ffn_up_exps', 'ffn_down_exps')


@dataclass(frozen=True)
class QuantRecipe:
    name: str
    description: str
    base_type: str
    tensor_types: tuple[tuple[str, str], ...]
    estimated_bpp: float
    cdr_traits: tuple[str, ...] = ()
    requires_traits: tuple[str, ...] = ()


def inspect_gguf_tensor_groups(gguf_path: str | Path) -> dict[str, Any]:
    """Read GGUF header metadata + tensor names/shapes (no full file load) and group by role."""
    path = Path(gguf_path)
    if not path.is_file():
        raise FileNotFoundError(f'GGUF not found: {path}')
    size_bytes = path.stat().st_size

    # Lightweight GGUF v2/v3 header parser to list tensor names without external deps
    groups = {'routed_moe_experts': 0, 'dense_ffn': 0, 'sensitive_core': 0, 'other': 0}
    expert_patterns: set[str] = set()
    try:
        with path.open('rb') as f:
            magic = f.read(4)
            if magic != b'GGUF':
                return {'path': str(path), 'size_gb': round(size_bytes / (1024**3), 3), 'is_moe': False, 'groups': groups}
            version, tensor_count, kv_count = struct.unpack('<IQQ', f.read(20))

            def _read_str() -> str:
                n = struct.unpack('<Q', f.read(8))[0]
                return f.read(n).decode('utf-8', errors='replace')

            def _skip_val(vtype: int) -> None:
                fixed = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
                if vtype in fixed:
                    f.seek(fixed[vtype], 1)
                elif vtype == 8:
                    _read_str()
                elif vtype == 9:
                    elem_type, arr_len = struct.unpack('<IQ', f.read(12))
                    if elem_type in fixed:
                        f.seek(fixed[elem_type] * arr_len, 1)
                    else:
                        for _ in range(arr_len):
                            _skip_val(elem_type)

            for _ in range(kv_count):
                _read_str()
                vtype = struct.unpack('<I', f.read(4))[0]
                _skip_val(vtype)

            for _ in range(tensor_count):
                tname = _read_str()
                ndims = struct.unpack('<I', f.read(4))[0]
                f.seek(8 * ndims + 4 + 8, 1)  # dims + ggml_type + offset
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
    except Exception:
        pass

    return {
        'path': str(path),
        'size_gb': round(size_bytes / (1024**3), 3),
        'is_moe': groups['routed_moe_experts'] > 0,
        'expert_patterns': sorted(expert_patterns),
        'groups': groups,
    }


def propose_quant_recipes(
    tensor_info: Mapping[str, Any],
    *,
    vram_budget_mib: int = 16376,
    allow_requantize: bool = True,
) -> list[QuantRecipe]:
    """Propose mixed-precision quantization recipes tailored to MoE vs dense architectures."""
    if not allow_requantize:
        return []
    recipes: list[QuantRecipe] = []
    if tensor_info.get('is_moe'):
        # 1. Higher-quality hybrid: gate/up experts -> q3_K, down experts kept at q4_K, sensitive untouched
        recipes.append(QuantRecipe(
            name='MoE_Q3K_DownQ4K',
            description='Routed ffn_{gate,up}_exps=q3_K, ffn_down_exps=q4_K; sensitive attention/shortconv/router/embd untouched',
            base_type='Q4_K_M',
            tensor_types=(
                ('ffn_gate_exps', 'q3_K'),
                ('ffn_up_exps', 'q3_K'),
                ('ffn_down_exps', 'q4_K'),
            ),
            estimated_bpp=3.85,
            cdr_traits=('moe_q3k_downq4k', 'mixed_precision'),
        ))
        # 2. Maximum speed + VRAM savings: all routed experts -> q3_K, sensitive untouched
        recipes.append(QuantRecipe(
            name='MoE_Q3K_Hybrid',
            description='All routed ffn_{gate,up,down}_exps=q3_K; sensitive attention/shortconv/router/embd untouched',
            base_type='Q4_K_M',
            tensor_types=(
                ('ffn_gate_exps', 'q3_K'),
                ('ffn_up_exps', 'q3_K'),
                ('ffn_down_exps', 'q3_K'),
            ),
            estimated_bpp=3.45,
            cdr_traits=('moe_q3k_hybrid', 'mixed_precision'),
        ))
    else:
        recipes.append(QuantRecipe(
            name='Dense_FFN_Q3K_Hybrid',
            description='Dense ffn_{gate,up}=q3_K, ffn_down=q4_K; sensitive attention/embd untouched',
            base_type='Q4_K_M',
            tensor_types=(
                ('ffn_gate', 'q3_K'),
                ('ffn_up', 'q3_K'),
                ('ffn_down', 'q4_K'),
            ),
            estimated_bpp=3.85,
            cdr_traits=('dense_q3k_hybrid', 'mixed_precision'),
        ))
    return recipes


def build_quant_pack(
    llama_quantize_bin: str | Path,
    source_gguf: str | Path,
    output_gguf: str | Path,
    recipe: QuantRecipe,
    *,
    threads: int = 24,
    allow_requantize: bool = True,
) -> Path:
    """Invoke ``llama-quantize`` with exact ``--tensor-type`` overrides to synthesize a custom pack."""
    out = Path(output_gguf)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(llama_quantize_bin)]
    if allow_requantize:
        cmd.append('--allow-requantize')
    for pattern, qtype in recipe.tensor_types:
        cmd.extend(['--tensor-type', f'{pattern}={qtype}'])
    cmd.extend([str(source_gguf), str(out), recipe.base_type, str(max(1, int(threads)))])
    subprocess.run(cmd, check=True)
    return out


def pack_to_slot_option(
    recipe: QuantRecipe,
    gguf_path: str | Path,
    *,
    kv_flags: Mapping[str, str] | None = None,
    extra_traits: Sequence[str] = (),
    requires_traits: Sequence[str] = (),
) -> SlotOption:
    """Wrap a verified custom GGUF pack into a CDR ``SlotOption`` for the Data (D) slot."""
    flags = {'-m': str(gguf_path)}
    if kv_flags:
        flags.update(kv_flags)
    traits = tuple(sorted(set(recipe.cdr_traits) | set(extra_traits)))
    req = tuple(sorted(set(recipe.requires_traits) | set(requires_traits)))
    return SlotOption(
        name=recipe.name,
        launch_flags=flags,
        cdr_traits=traits,
        requires_traits=req,
        gate_policy='quality_non_inferiority',
    )


def write_quant_cc_receipt(out_path: str | Path, payload: Mapping[str, Any]) -> Path:
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
    return dest
