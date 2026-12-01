from jiuwenswarm.factory.capsules import capsule_rows, format_capsules
from jiuwenswarm.factory.cli import main


def test_real_capsules(capsys):
    rows = capsule_rows()
    assert all(r['valid'] for r in rows)
    preloader = next(row for row in rows if row['id'] == 'engine.build_expert_residency_preloader')
    assert preloader['binding'] == 'native'
    assert {'verify', 'check_ranking'} <= set(preloader['capabilities'])
    output = format_capsules(rows, True)
    assert output.count('✓ valid') == len(rows)
    assert f"{len(rows)} capsules · {sum(len(r['capabilities']) for r in rows)} capabilities" in output
    assert 'factory.components.expert_fill' in output
    assert '\x1b' not in output
    assert max(map(len, output.splitlines())) <= 100
    main(['capsules', '--plain'])
    assert capsys.readouterr().out.rstrip() == output
