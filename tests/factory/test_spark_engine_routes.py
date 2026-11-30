"""Builder and target are separate: native arm64, cross on x86-64, GPU checks only on the target."""
import os
from pathlib import Path

import pytest

from jiuwenswarm.factory import lab_build, spark_engine


def test_builder_route_allows_cross_only_with_a_toolchain(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_CROSS_TOOLCHAIN', raising=False)
    assert spark_engine.builder_route('aarch64') == ('native', None)
    with pytest.raises(ValueError, match='emulation is not admitted'):
        spark_engine.builder_route('x86_64')
    toolchain = tmp_path / 'aarch64-cuda13.toolchain.cmake'
    toolchain.write_text('# toolchain\n')
    monkeypatch.setenv('FACTORY_CROSS_TOOLCHAIN', str(toolchain))
    assert spark_engine.builder_route('x86_64') == ('cross', str(toolchain))
    monkeypatch.setenv('FACTORY_BUILD_ON_TARGET', '0')
    assert not spark_engine.builder_is_target()


def test_runtime_layers_split_by_change_rate_and_keep_equal_bytes_equal(tmp_path):
    build = tmp_path / 'build'
    build.mkdir()
    for name, data in (('llama-server', b'exe-1'), ('libllama.so.1', b'llama'), ('libggml-cuda.so.1', b'ggml'),
                       ('libcublas.so.13', b'cublas')):
        (build / name).write_bytes(data)
    context = tmp_path / 'image'
    files = sorted(build.iterdir())
    layers = lab_build.stage_runtime(context, files, {'llama-server'})
    assert layers == dict(toolkit=['libcublas.so.13'], ggml=['libggml-cuda.so.1'], engine=['libllama.so.1'], bin=['llama-server'])
    before = {p.name: p.stat().st_mtime for p in (context / 'layers').rglob('*') if p.is_file()}
    (build / 'llama-server').write_bytes(b'exe-2')  # same size, other bytes
    lab_build.stage_runtime(context, files, {'llama-server'})
    after = {p.name: p.stat().st_mtime for p in (context / 'layers').rglob('*') if p.is_file()}
    assert after['libcublas.so.13'] == before['libcublas.so.13'] and after['llama-server'] != before['llama-server']
    assert (context / 'layers' / 'bin' / 'llama-server').read_bytes() == b'exe-2'
    dockerfile = lab_build.runtime_dockerfile('base@sha256:' + '0' * 64, '/opt/llamacpp', 'llama-server')
    spark = (Path(spark_engine.__file__).resolve().parents[2] / 'deploy/spark/Runtime.Dockerfile').read_text()
    order = [line.split()[1] for line in dockerfile.splitlines() if line.startswith('COPY')]
    assert order == [line.split()[1] for line in spark.splitlines() if line.startswith('COPY')]
