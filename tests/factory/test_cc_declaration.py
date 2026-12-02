import os

import pytest

from jiuwenswarm.factory import node_check, scheduler, scheduler_brief
from jiuwenswarm.factory.cc_declaration import parse_declaration


def test_cached_declaration_returns_an_independent_yaml_graph():
    content = 'ports: &ports [on, 2026-12-01, !!binary YQ==]\nalias: *ports\n'
    first = parse_declaration(content)
    second = parse_declaration(content)
    assert first == second
    assert first['ports'] is first['alias']
    first['alias'].clear()
    assert second['ports'][0] is True
    assert second['ports'][1].isoformat() == '2026-12-01'
    assert second['ports'][2] == b'a'
    assert parse_declaration(content) == second


def test_inventory_and_lookup_read_live_declarations_and_respect_roots(tmp_path, monkeypatch):
    root = tmp_path / 'root'
    shadow = tmp_path / 'shadow'
    original = 'id: test.first\nversion: 1.0.0\ncapabilities: {first: {}}\n'
    for base in (root, shadow):
        folder = base / 'capsule'
        folder.mkdir(parents=True)
        (folder / 'cc.yaml').write_text(original, encoding='utf-8')
    folder = root / 'capsule'
    manifest = folder / 'cc.yaml'
    guide = folder / 'README.md'
    guide.write_text('Original purpose.\n', encoding='utf-8')
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)

    first = scheduler.catalog()
    assert first['test.first']['purpose'] == 'Original purpose.'
    first['test.first']['capabilities'].clear()
    assert scheduler.catalog()['test.first']['capabilities'] == ['first']
    assert node_check.capsule_folder('test.first', [root, shadow]) == folder
    assert node_check.capsule_folder('test.first', [shadow, root]) == shadow / 'capsule'
    guide.write_text('Current purpose.\n', encoding='utf-8')
    assert scheduler.catalog()['test.first']['purpose'] == 'Current purpose.'

    before = manifest.stat()
    manifest.write_text(original.replace('first', 'other'), encoding='utf-8')
    os.utime(manifest, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert manifest.stat().st_size == before.st_size
    current = scheduler.catalog()
    assert set(current) == {'test.other'}
    assert current['test.other']['purpose'] == 'Current purpose.'
    assert node_check.capsule_folder('test.first', [root, shadow]) == shadow / 'capsule'
    assert node_check.capsule_folder('test.other', [root, shadow]) == folder

    manifest.write_text('id: [\n', encoding='utf-8')
    assert scheduler.catalog() == {}
    with pytest.raises(node_check.CheckError, match='Cannot read capsule declaration'):
        node_check.capsule_folder('test.first', [root, shadow])
