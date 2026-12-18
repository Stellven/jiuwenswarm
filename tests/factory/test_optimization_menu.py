"""The continuation menu preserves the enrolled catalog and adds native neighbors."""

from copy import deepcopy
import json
import subprocess
import sys

import pytest

from jiuwenswarm.factory import engine_generation as generator
from jiuwenswarm.factory.optimization_menu import MAX_NEW_OPTIONS, build_menu


AXES = ['lookup', 'graph_opt', 'route_norm', 'residual', 'draft_min', 'poll', 'threads_batch', 'graph_chunk']
PARENT = {'flash_attention': True, 'speculation': {
    'mode': 'ngram-mod', 'batch': 8, 'lookup': 32, 'exact': False,
    'tuning': {'draft_min': 4, 'poll': 100, 'threads': 8, 'hybrid': 1},
}}


def axis_changes(base, recipe):
    a, b = base['speculation'], recipe['speculation']
    return {key for key in generator.DOMAINS
            if a.get(key, a.get('tuning', {}).get(key, generator.DOMAINS[key][0])) !=
            b.get(key, b.get('tuning', {}).get(key, generator.DOMAINS[key][0]))}


def test_native_runtime_menu_preserves_catalog_and_balances_approved_axes():
    old = [
        {'name': 'stock', 'recipe': deepcopy(PARENT)},
        {'name': 'runtime-2', 'recipe': generator.mutate(PARENT, {'threads': 6})},
        {'name': 'runtime-3', 'recipe': generator.mutate(PARENT, {'lookup': 24})},
    ]
    original = deepcopy(old)
    payload = {'parent': PARENT, 'axes': AXES, 'runtime_options': old}
    menu = build_menu(**payload)['runtime_options']
    assert old == original
    assert menu[:len(old)] == original
    assert len(menu) == len(old) + MAX_NEW_OPTIONS
    assert len({generator.key(item['recipe']) for item in menu}) == len(menu)
    assert len({item['name'] for item in menu}) == len(menu)
    for item, axis in zip(menu[len(old):], AXES, strict=True):
        assert axis_changes(PARENT, item['recipe']) == {axis}
        assert item['recipe']['speculation']['batch'] == 8
        assert item['recipe']['speculation']['exact'] is False
        assert item['recipe']['flash_attention'] is True
    receipt = subprocess.run(
        [sys.executable, '-B', '-m', 'jiuwenswarm.factory.optimization_menu'],
        input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=30,
    )
    assert json.loads(receipt.stdout)['runtime_options'] == menu


def test_native_runtime_menu_masks_all_requested_switches_that_are_already_pinned():
    old = [{'name': 'stock', 'recipe': PARENT}]
    pins = ['GGML_CUDA_GRAPH_OPT', 'GGML_CUDA_GRAPH_CHUNK_SIZE', 'LLAMA_CUDA_NORM_OPT', 'LLAMA_KERNEL_FUSE']
    options = build_menu(PARENT, AXES, old, pinned_switches=pins)['runtime_options'][1:]
    available = set().union(*(axis_changes(PARENT, entry['recipe']) for entry in options))
    assert available == {'lookup', 'draft_min', 'poll', 'threads_batch'}
    assert [next(iter(axis_changes(PARENT, item['recipe']))) for item in options[:4]] == [
        'lookup', 'draft_min', 'poll', 'threads_batch',
    ]
    with pytest.raises(ValueError, match='override a pinned build switch'):
        build_menu(PARENT, ['poll'], old, pinned_switches=['LLAMA_HYBRID_MEM_OPT'])


def test_native_runtime_menu_rejects_unenrolled_parent_or_duplicate_catalog():
    old = [{'name': 'stock', 'recipe': PARENT}]
    with pytest.raises(ValueError, match='distinct approved'):
        build_menu(PARENT, ['arbitrary_environment'], old)
    with pytest.raises(ValueError, match='outside the enrolled catalog'):
        build_menu(generator.mutate(PARENT, {'lookup': 12}), ['poll'], old)
    with pytest.raises(ValueError, match='option names and recipes must be distinct'):
        build_menu(PARENT, ['poll'], old + [{'name': 'copy', 'recipe': PARENT}])
