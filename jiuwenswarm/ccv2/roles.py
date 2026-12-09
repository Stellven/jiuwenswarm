"""Read the factory audience and material kind declared by a capsule."""
from .ccv2 import contained, read_json


def read_audience_roles(declaration, bundle):
    return _read_role_metadata(declaration, bundle, require_audience=True)


def read_role_metadata(declaration, bundle, *, legacy=False):
    """Read the declared roles, preserving audience metadata when present."""
    return _read_role_metadata(declaration, bundle, legacy=legacy)


def _read_role_metadata(declaration, bundle, *, legacy=False, require_audience=False):
    cc = declaration['id']
    descriptor = declaration.get('materials', {}).get('roles')
    if descriptor is None:
        if require_audience:
            raise ValueError(f'{cc}: missing factory-roles/2 roles material')
        return {section: {name: value.get('kind', default) if legacy else default
                          for name, value in declaration.get(section, {}).items()}
                for section, default in [('capabilities', 'tool'), ('materials', 'reference')]}
    try:
        path = contained(bundle, descriptor['path'])
        if path.stat().st_size > 65536:
            raise ValueError('roles material exceeds 64 KiB')
        roles = read_json(path)
        role_format = roles.get('format') if isinstance(roles, dict) else None
        if require_audience and role_format != 'factory-roles/2':
            raise ValueError(f'expected factory-roles/2, found {role_format!r}')
        if role_format not in ('factory-roles/1', 'factory-roles/2'):
            raise ValueError(f'invalid roles format {role_format!r}')
        if not {'format', 'capabilities', 'materials'}.issubset(roles) or not set(roles).issubset({'format', 'capabilities', 'materials', 'agent_contract'}):
            raise ValueError('expected format, capabilities and materials')
        for section, kinds in [('capabilities', {'tool'}), ('materials', {'reference', 'component', 'skill', 'method'})]:
            entries = roles[section]
            declared = set(declaration.get(section, {}))
            if not isinstance(entries, dict) or set(entries) - declared:
                raise ValueError(f'{section} names undeclared entries or is not an object')
            if role_format == 'factory-roles/1':
                if any(value not in kinds for value in entries.values()):
                    raise ValueError('Unsupported passive role')
                continue
            if declared - set(entries) - ({'roles'} if section == 'materials' else set()):
                raise ValueError(f'{section} must classify each declared entry')
            for name, role in entries.items():
                if (not isinstance(role, dict) or set(role) != {'kind', 'for'} or
                        role['kind'] not in kinds or role['for'] not in ('actor', 'checker', 'both')):
                    raise ValueError(f'{section}.{name} needs a valid kind and for')
        return roles
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError(f'{cc}: {exc}') from exc


def read_roles(declaration, bundle, *, legacy=False):
    """Project roles to their kinds for component readers."""
    roles = read_role_metadata(declaration, bundle, legacy=legacy)
    if roles.get('format') == 'factory-roles/2':
        return dict(roles, **{
            section: {name: value['kind'] for name, value in roles[section].items()}
            for section in ('capabilities', 'materials')
        })
    return roles
