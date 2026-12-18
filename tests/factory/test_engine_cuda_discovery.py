from jiuwenswarm.factory.engine_source_discovery import _cuda_sites

import json
import shutil
import subprocess

import pytest

from jiuwenswarm.factory import engine_cuda_branch as branch, engine_source_discovery as discovery


def _dispatcher():
    return '\n'.join([branch.FUSE, '    if (node->op == GGML_OP_INDEX) {',
                      '        const int a = 1;', '        return a;', '    }',
                      '    if (match({ GGML_OP_INDEX, GGML_OP_ADD })) {',
                      '        const int b = 2;', '        return b;', '    }', '    return 0;', '}',
                      branch.ROW, branch.SPAN, branch.COUNT, branch.FORMAT, branch.VALUES, branch.CALL])


def test_dispatch_probe_changes_only_supported_host_dispatch_and_counts_synchronized_spans():
    src = _dispatcher()
    edited = src.replace('int b = 2', 'int b = 3')
    output = branch.instrument(src, edited, 'a' * 64)
    assert output.index('int a = 1') < output.index('rsi_probe_hit = true') < output.index('int b = 3')
    assert 'ggml_cuda_try_fuse<profile>' in output
    assert 'aggregate.rsi_probe_hits += sample.rsi_probe_hit' in output
    assert 'a' * 64 in output
    for bad in (edited + '// outside', src, edited.replace(branch.CALL, ''), edited.replace('int b', 'int rsi_probe_hit')):
        with pytest.raises(ValueError):
            branch.instrument(src, bad, 'a' * 64)


def test_ranked_dispatch_advances_past_tested_and_unmappable_targets(monkeypatch):
    src = _dispatcher()
    monkeypatch.setattr(discovery, '_file_contents', lambda *_: [('src/foo.cu', src)])
    monkeypatch.setattr(discovery.source, '_read_file', lambda *_: src.encode())
    first = dict(op='INDEX+ADD', shape=[1, 1, 1, 1], gpu_us_per_token=45)
    second = dict(first, op='INDEX', gpu_us_per_token=43)
    third = dict(first, shape=[2, 1, 1, 1], gpu_us_per_token=41)
    probe = dict(top_ops=[first, second, third])
    result = discovery._ranked_dispatch(None, 'tree', [], probe, {}, {'candidates': []}, [first])
    assert result['ranking']['rank'] == 3
    assert result['ranking']['skipped'] == [dict(rank=1, reason='tested'), dict(rank=2, reason='no-instrumentable-site')]
    assert result['candidates'][0]['gpu_operation']['site_line'] == 6
    assert result['candidates'][0]['start_line'] == 6 and result['candidates'][0]['end_line'] == 9
    assert 'int a' not in result['candidates'][0]['content'] and 'return 0' not in result['candidates'][0]['content']
    exhausted = discovery._ranked_dispatch(None, 'tree', [], probe, {}, {'candidates': []}, [first, third])
    assert exhausted['ranking']['target'] is None and not exhausted['candidates']


def test_typed_loop_dispatch_only_allows_the_measured_branch_body(monkeypatch):
    body = """    for (ggml_op op : { GGML_OP_FOO, GGML_OP_BAR }) {
        if (ggml_cuda_can_fuse(cgraph, i, { op, GGML_OP_ADD }, {})) {
            sibling();
        } else if (ggml_cuda_can_fuse(cgraph, i, { op, op, GGML_OP_GLU }, {})) {
            selected();
        }
    }"""
    text = _dispatcher().replace('    return 0;', body + '\n    return 0;')
    path = 'ggml/src/ggml-cuda/ggml-cuda.cu'
    monkeypatch.setattr(discovery, '_file_contents', lambda *args: [(path, text)])
    monkeypatch.setattr(discovery.source, '_read_file', lambda *args: text.encode())
    target = dict(op='BAR+BAR+GLU', shape=[32, 1, 1, 1], gpu_us_per_token=22)

    def find(excluded):
        return discovery._ranked_dispatch(None, 'tree', [], {'top_ops': [target]},
                                          excluded, {'candidates': []}, [])['candidates']

    row, = find({})
    assert row['content'].strip() == 'selected();'
    assert not find({path: [(row['start_line'] - 1, row['end_line'])]})
    target['op'] = 'OTHER+OTHER+GLU'
    assert not find({})
    assert not list(discovery.loop_fusion_sites(body.replace('sibling();', 'op = other;'), ['BAR', 'BAR', 'GLU']))


def test_helper_dispatch_excludes_adjacent_topk_even_with_nested_braces_and_comments():
    text = '''    if (node->op == GGML_OP_SSM_SCAN) {
        int skipped = attempt(node);
        if (skipped) {
            trace("}"); // }
            return skipped;
        }
    }
    if (node->op == GGML_OP_SOFT_MAX) {
        return topk(node);
    }
'''
    row = dict(content=text, start_line=150, end_line=159)
    scoped = discovery._dispatch_excerpt(row, 150, ['SSM_SCAN'])
    assert scoped['end_line'] == 156 and scoped['content'] == ''.join(text.splitlines(True)[:7])
    assert discovery._dispatch_excerpt(row, 150, ['SOFT_MAX']) is None
    assert discovery._dispatch_excerpt(row, 150, ['SSM_SCAN', 'SOFT_MAX']) is None


@pytest.mark.skipif(not shutil.which('c++'), reason='C++17 compiler unavailable')
def test_native_branch_counts_only_profiled_hits_on_successful_dispatch(tmp_path):
    # Exercise the same C++ substitutions as the pinned CUDA ABI, without a
    # device. Two successful ordinary calls, a miss and a hit must count once.
    original = r'''
#include <cinttypes>
#include <cstdio>
struct ggml_cgraph {};
struct ggml_backend_cuda_context {};
''' + branch.FUSE + r'''
    if (i == 1) {
        return 4;
    }
    return 0;
}
using cudaEvent_t = int;
using key = int;
''' + branch.ROW + '\n' + branch.SPAN + r'''
static row aggregate;
void collect(const span & sample) {
    ++aggregate.calls;
}
void emit(const row & item) {
    std::printf("{\"calls\":%" PRIu64 ",\"gpu_us\":%.6f}\n", item.calls, item.us);
}
template<bool profile> int invoke(int i) {
    ggml_backend_cuda_context * cuda_ctx = nullptr;
    ggml_cgraph * cgraph = nullptr;
    span timing{};
    int nodes_to_skip = ggml_cuda_try_fuse(cuda_ctx, cgraph, i);
    if constexpr (profile) { collect(timing); }
    return nodes_to_skip;
}
int main() {
    if (invoke<false>(2) != 4 || invoke<false>(2) != 4 ||
        invoke<true>(1) != 0 || invoke<true>(2) != 4) return 1;
    emit(aggregate);
}
'''
    changed = original.replace('i == 1', 'i == 2')
    source = branch.instrument(original, changed, 'e' * 64)
    binary = tmp_path / 'dispatch'
    subprocess.run(['c++', '-std=c++17', '-x', 'c++', '-', '-o', str(binary)], check=True, text=True, input=source)
    assert json.loads(subprocess.check_output([str(binary)])) == {
        'calls': 2, 'gpu_us': 0, 'site': 'e' * 64, 'hits': 1,
    }


def test_timed_fusion_prefers_an_ordered_cuda_guard_over_a_generic_helper():
    source = """static void cuda_mul_mat_id(int x) {
        if (x) { return; }
    }
    // GGML_OP_MUL_MAT_ID GGML_OP_GLU
    if (a == GGML_OP_MUL_MAT_ID && b == GGML_OP_GLU) {
        return true;
    }
    """
    probe = {'top_ops': [{'op': 'MUL_MAT_ID+GLU', 'gpu_us_per_token': 88.0}]}
    path = 'ggml/src/fusion.cu'
    sites = _cuda_sites([(path, source), ('src/options.cpp', source)], probe, {})
    assert sites[0][1:5] == (-2, path, 4, 'mul_mat_id')
    assert len(sites) == 2
    assert not _cuda_sites([(path, source)], probe, {path: [(0, 5)]})
    assert not _cuda_sites([(path, source)], {'top_ops': [{'op': 'ADD', 'gpu_us_per_token': 2}]}, {})
