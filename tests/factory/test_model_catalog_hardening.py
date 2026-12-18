"""Seeded negative-control and hardening tests for GGUF header identity, catalog locking, and Windows atomic_json."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading

import pytest

from jiuwenswarm.factory import contract, model_catalog, profile_measurements


def _pack_str(val: str) -> bytes:
    raw = val.encode('utf-8')
    return struct.pack('<Q', len(raw)) + raw


def _write_gguf(
    path: Path,
    *,
    version: int = 3,
    arch: str = 'granitehybrid',
    name: str = 'Granite 4.0 H Tiny',
    file_type: int | None = None,
    tensors: list[tuple[str, tuple[int, ...], int]] | None = None,
    raw_ndims_override: int | None = None,
    truncate_after_header: bool = False,
) -> Path:
    kvs: list[tuple[str, int, bytes]] = [
        ('general.architecture', 8, _pack_str(arch)),
        ('general.name', 8, _pack_str(name)),
    ]
    if file_type is not None:
        kvs.append(('general.file_type', 4, struct.pack('<I', file_type)))

    tensor_rows = tensors if tensors is not None else [
        ('token_embd.weight', (128, 128), 12),
        ('blk.0.ffn_gate_exps.weight', (128, 128, 4), 12),
    ]

    buf = bytearray()
    buf += b'GGUF'
    buf += struct.pack('<IQQ', version, len(tensor_rows), len(kvs))
    for k, vtype, raw_v in kvs:
        buf += _pack_str(k)
        buf += struct.pack('<I', vtype)
        buf += raw_v

    if truncate_after_header:
        buf += _pack_str('blk.0.truncated.weight')
        path.write_bytes(bytes(buf))
        return path

    for tname, dims, ggml_type in tensor_rows:
        buf += _pack_str(tname)
        ndims = raw_ndims_override if raw_ndims_override is not None else len(dims)
        buf += struct.pack('<I', ndims)
        for d in dims:
            buf += struct.pack('<Q', d)
        buf += struct.pack('<IQ', ggml_type, 0)

    # Pad to 32-byte alignment + minimal tensor bytes for strict header readers
    rem = len(buf) % 32
    if rem:
        buf += b'\x00' * (32 - rem)
    buf += b'\x00' * 4096
    path.write_bytes(bytes(buf))
    return path


def test_gguf_general_file_type_overrides_spoofed_filename(tmp_path: Path) -> None:
    spoofed = _write_gguf(
        tmp_path / 'granite-Q2_K.gguf',
        version=3,
        file_type=15,
        tensors=[
            ('token_embd.weight', (256, 256), 12),
            ('blk.0.ffn_gate_exps.weight', (256, 256, 4), 12),
        ],
    )
    meta = model_catalog.inspect_gguf_metadata(spoofed)
    assert meta['detected_quant'] == 'Q4_K_M'
    assert meta['file_type_id'] == 15
    assert meta['quant_source'] == 'general.file_type'

    resolved_path, resolved_meta = model_catalog.resolve_model_pack_path(model_path=str(spoofed))
    assert resolved_path == spoofed.resolve()
    assert resolved_meta['quant'] == 'Q4_K_M'


def test_gguf_missing_file_type_derives_quant_from_weight_tensor_ggml_type(tmp_path: Path) -> None:
    gguf_file = _write_gguf(
        tmp_path / 'granite-Q2_K.gguf',
        version=3,
        file_type=None,
        tensors=[
            ('blk.0.attn_norm.weight', (256,), 0),
            ('blk.0.ffn_norm.weight', (256,), 0),
            ('blk.0.ssm_conv1d.weight', (4, 256), 0),
            ('blk.0.ffn_gate_inp.weight', (256, 8), 0),
            ('blk.0.ffn_gate_exps.weight', (256, 256, 8), 12),
            ('blk.0.ffn_up_exps.weight', (256, 256, 8), 12),
            ('blk.0.ffn_down_exps.weight', (256, 256, 8), 14),
        ],
    )
    meta = model_catalog.inspect_gguf_metadata(gguf_file)
    assert meta['detected_quant'] == 'Q4_K'
    assert meta['quant_source'] == 'tensor_ggml_type'
    assert meta['tensor_type_counts'] == {'F32': 4, 'Q4_K': 2, 'Q6_K': 1}

    # Empty-tensor GGUF with no file_type falls back to filename regex, then 'unspecified'
    empty_named = tmp_path / 'custom-Q5_K_M.gguf'
    empty_named.write_bytes(b'GGUF' + struct.pack('<IQQ', 3, 0, 0))
    empty_meta = model_catalog.inspect_gguf_metadata(empty_named)
    assert empty_meta['detected_quant'] == 'Q5_K_M'
    assert empty_meta['quant_source'] == 'filename'

    empty_unnamed = tmp_path / 'mystery.gguf'
    empty_unnamed.write_bytes(b'GGUF' + struct.pack('<IQQ', 3, 0, 0))
    unnamed_meta = model_catalog.inspect_gguf_metadata(empty_unnamed)
    assert unnamed_meta['detected_quant'] == 'unspecified'
    assert unnamed_meta['quant_source'] == 'unspecified'

    # Unquantized F16 weights without file_type still beat spoofed Q2_K filename
    f16_spoofed = _write_gguf(
        tmp_path / 'dense-Q2_K.gguf',
        version=3,
        file_type=None,
        tensors=[
            ('blk.0.attn_norm.weight', (256,), 0),
            ('blk.0.attn_q.weight', (256, 256), 1),
            ('blk.0.ffn_gate.weight', (256, 512), 1),
        ],
    )
    f16_meta = model_catalog.inspect_gguf_metadata(f16_spoofed)
    assert f16_meta['detected_quant'] == 'F16'
    assert f16_meta['quant_source'] == 'tensor_ggml_type'


def test_malformed_gguf_version_ndims_and_truncation_rejected(tmp_path: Path) -> None:
    bad_ver = _write_gguf(tmp_path / 'bad-ver-Q4_K_M.gguf', version=99, file_type=15)
    with pytest.raises(ValueError, match='version'):
        model_catalog.inspect_gguf_metadata(bad_ver)

    ver_v1 = _write_gguf(tmp_path / 'v1-Q4_K_M.gguf', version=1, file_type=15)
    with pytest.raises(ValueError, match='version'):
        model_catalog.inspect_gguf_metadata(ver_v1)

    bad_ndims = _write_gguf(
        tmp_path / 'bad-ndims-Q4_K_M.gguf',
        version=3,
        file_type=15,
        tensors=[('blk.0.attn_q.weight', (128, 128), 12)],
        raw_ndims_override=99,
    )
    with pytest.raises(ValueError, match='dimensions'):
        model_catalog.inspect_gguf_metadata(bad_ndims)

    zero_ndims = _write_gguf(
        tmp_path / 'zero-ndims-Q4_K_M.gguf',
        version=3,
        file_type=15,
        tensors=[('blk.0.attn_q.weight', (), 12)],
        raw_ndims_override=0,
    )
    with pytest.raises(ValueError, match='dimensions'):
        model_catalog.inspect_gguf_metadata(zero_ndims)

    truncated = _write_gguf(
        tmp_path / 'truncated-Q4_K_M.gguf',
        version=3,
        file_type=15,
        truncate_after_header=True,
    )
    with pytest.raises(ValueError, match='Truncated'):
        model_catalog.inspect_gguf_metadata(truncated)

    valid_v2 = _write_gguf(tmp_path / 'valid-v2.gguf', version=2, file_type=10)
    v2_meta = model_catalog.inspect_gguf_metadata(valid_v2)
    assert v2_meta['gguf_version'] == 2
    assert v2_meta['detected_quant'] == 'Q2_K'


def test_shared_gguf_tables_between_model_catalog_and_profile_measurements(tmp_path: Path) -> None:
    assert hasattr(model_catalog, 'GGUF_FILE_TYPE_MAP')
    assert hasattr(model_catalog, 'GGML_TYPE_MAP')
    assert profile_measurements.GGUF_FILE_TYPE_MAP is model_catalog.GGUF_FILE_TYPE_MAP
    assert profile_measurements.GGML_TYPE_MAP is model_catalog.GGML_TYPE_MAP
    assert model_catalog.GGUF_FILE_TYPE_MAP[15] == 'Q4_K_M'
    assert model_catalog.GGML_TYPE_MAP[12] == 'Q4_K'
    assert profile_measurements.measured_quant([{'metadata': {'general.file_type': 15}}]) == 'q4_k_m'
    assert profile_measurements.measured_quant([
        {'metadata': {'general.file_type': 15}},
        {'metadata': {'general.file_type': 10}},
    ]) is None
    assert profile_measurements.measured_quant([{'metadata': {}}]) is None
    assert profile_measurements._GGUF_QUANT[15] == 'q4_k_m'
    assert set(profile_measurements._GGUF_QUANT) == set(model_catalog.GGUF_FILE_TYPE_MAP)

    # Strictly valid GGUF with Q8_0 tensor (layout known to model_layout.inspect_gguf) + file_type=15
    strict_gguf = _write_gguf(
        tmp_path / 'strict-Q2_K.gguf',
        version=3,
        file_type=15,
        tensors=[('blk.0.attn_q.weight', (32, 1), 8)],
    )
    assert profile_measurements.model_quant(strict_gguf) == 'q4_k_m'


def test_concurrent_register_model_entry_persists_all_16_entries(tmp_path: Path) -> None:
    registry = tmp_path / 'registry.json'
    gguf_files = [
        _write_gguf(tmp_path / f'model-{idx:02d}-Q2_K.gguf', version=3, file_type=15, name=f'Model {idx:02d}')
        for idx in range(16)
    ]

    barrier = threading.Barrier(16)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            model_catalog.register_model_entry(
                {
                    'local_path': str(gguf_files[idx]),
                    'model_id': f'model/concurrent-{idx:02d}',
                    'pack_id': f'pack-{idx:02d}',
                },
                registry_path=registry,
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f'Concurrent registration raised: {errors!r}'
    raw = json.loads(registry.read_text(encoding='utf-8'))
    entries = raw['entries']
    assert len(entries) == 16
    ids = {e['model_id'] for e in entries}
    assert ids == {f'model/concurrent-{i:02d}' for i in range(16)}
    assert all(e['quant'] == 'Q4_K_M' for e in entries)


def test_cross_process_register_model_entry_persists_all_entries(tmp_path: Path) -> None:
    registry = tmp_path / 'proc-registry.json'
    procs: list[subprocess.Popen[str]] = []
    worker_code = (
        'import sys; from pathlib import Path; '
        'from jiuwenswarm.factory import model_catalog; '
        'idx = int(sys.argv[1]); reg = Path(sys.argv[2]); '
        'model_catalog.register_model_entry('
        '{"hf_repo": f"org/proc-model-{idx}", "model_id": f"model/proc-{idx}", "pack_id": f"pack-{idx}", "quant": "Q4_K_M"}, '
        'registry_path=reg)'
    )
    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONPATH=repo_root)
    for idx in range(6):
        procs.append(
            subprocess.Popen(
                [sys.executable, '-c', worker_code, str(idx), str(registry)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
        )
    for p in procs:
        out, err = p.communicate(timeout=30)
        assert p.returncode == 0, f'Subprocess failed: stdout={out!r} stderr={err!r}'

    raw = json.loads(registry.read_text(encoding='utf-8'))
    ids = {e['model_id'] for e in raw['entries']}
    assert ids == {f'model/proc-{i}' for i in range(6)}


def test_contract_atomic_json_succeeds_on_windows_and_leaves_no_temp_files(tmp_path: Path) -> None:
    dest = tmp_path / 'nested' / 'state.json'
    payload = {'schema': 'test/1', 'items': [1, 2, 3], 'ok': True}
    contract.atomic_json(dest, payload)
    assert dest.is_file()
    assert json.loads(dest.read_text(encoding='utf-8')) == payload
    leftovers = list(dest.parent.glob('.pending-*'))
    assert leftovers == []
