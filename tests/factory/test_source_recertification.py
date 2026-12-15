from hashlib import sha256
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory.actor_source_tools import register


HEAD = 'a' * 40
TREE = 'b' * 40
DIGEST = sha256(b'abcdef').hexdigest()


def test_bound_recheck_returns_only_new_exact_native_receipts():
    calls = []

    def call(release, capability, value):
        assert release == 'bound-current-release'
        calls.append((capability, value))
        if capability == 'inspect':
            result = dict(head=HEAD, tree=TREE, root='/bound-checkout', status='')
        else:
            assert value['path'] == 'src/engine.cpp'
            result = dict(path=value['path'], sha256=DIGEST, bytes=6, text='bcd', next_offset=4)
        return dict(call=f'native-{len(calls)}', complete=True, state='succeeded', completeness='complete',
                    outputs=dict(result=result))

    tools = {}
    server = SimpleNamespace(tool=lambda: lambda fn: tools.setdefault(fn.__name__, fn))
    host = SimpleNamespace(call=call, describe=lambda release: {'capabilities': {'inspect': {}, 'read': {}}})
    catalog = SimpleNamespace(dispatch_digest='active-dispatch', host=host,
                              release_for=lambda name: 'bound-current-release')
    register(server, catalog)
    recheck = tools['cc_source_recheck_ranges']
    row = {'path': 'src/engine.cpp', 'offset': 1, 'end_offset': 4, 'sha256': DIGEST}
    with pytest.raises(ValueError, match='bounded'):
        recheck(HEAD, [dict(row, end_offset=100000)])
    assert not calls
    result = recheck(HEAD, [row])
    assert result['dispatch'] == 'active-dispatch'
    assert result['checkout'] == {'root': '/bound-checkout', 'head': HEAD, 'tree': TREE}
    assert result['ranges'] == [dict(row, bounded_read_call_ids=['native-2'])]
    assert [name for name, _ in calls] == ['inspect', 'read', 'inspect']
    with pytest.raises(ValueError, match='clean checkout'):
        recheck('c' * 40, [row])
    assert [name for name, _ in calls] == ['inspect', 'read', 'inspect', 'inspect']
