"""Select exactly one audience's kit from a verified CCv2 release."""
from pathlib import Path

import yaml

from jiuwenswarm.ccv2.ccv2 import Host, contained
from jiuwenswarm.ccv2.roles import read_audience_roles


def _kit(cc_id, audience, roots, require_rules=True):
    from .controller import factory_home
    from .node_check import capsule_folder
    try:
        host = Host(factory_home() / 'ccstore')
        if isinstance(roots, dict):
            release = roots[cc_id]['release']
        else:
            release = host.prepare(capsule_folder(cc_id, roots))
        declaration, bundle = host.release(release)
        if declaration['id'] != cc_id:
            raise ValueError(f'release {release} belongs to {declaration["id"]}')
        return release_kit(declaration, bundle, audience, require_rules=require_rules)
    except (KeyError, TypeError, OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f'{cc_id}: {exc}') from exc


def release_kit(declaration, bundle, audience, require_rules: bool = True):
    roles = read_audience_roles(declaration, bundle)
    materials = {name: str(contained(bundle, declaration['materials'][name]['path']))
                 for name, role in roles['materials'].items()
                 if name != 'roles' and role['for'] in (audience, 'both')}
    for path in materials.values():
        if not Path(path).is_file():
            raise ValueError(f'{declaration["id"]}: missing material {path}')
    kit = dict(materials=materials, capabilities=[name for name, role in roles['capabilities'].items()
                                                 if role['for'] in (audience, 'both')])
    if audience == 'checker':
        rules = [name for name, path in materials.items()
                 if roles['materials'][name]['for'] == 'checker' and Path(path).name in ('CHECKER.md', 'VALIDATION.md')]
        if not rules:
            if require_rules:
                raise ValueError(f'{declaration["id"]}: bound CC needs checker-only CHECKER.md or VALIDATION.md')
        else:
            kit['rules'] = next((name for name in rules if Path(materials[name]).name == 'CHECKER.md'), rules[0])
            if not Path(materials[kit['rules']]).read_text(encoding='utf-8').strip():
                raise ValueError(f'{declaration["id"]}: checker rules are empty')
    return kit


def actor_kit(cc_id, roots=None):
    return _kit(cc_id, 'actor', roots)


def checker_kit(cc_id, roots=None, require_rules: bool = True):
    return _kit(cc_id, 'checker', roots, require_rules=require_rules)
