"""Inventory declarations using the CC-v2 loader and validator."""
from pathlib import Path

from jiuwenswarm.ccv2.ccv2 import load, tree_files
from jiuwenswarm.ccv2.roles import read_roles
from .story import paint, wrap


def capsule_row(path, declaration, files):
    roles = read_roles(declaration, path.parent, legacy=True)
    caps = declaration.get('capabilities', {})
    materials = declaration.get('materials', {})
    bindings = declaration.get('bindings', {})
    return dict(id=declaration['id'], version=declaration['version'],
                binding=','.join(sorted({b['kind'] for b in bindings.values()})) or 'material-only',
                materials={key: roles['materials'].get(key, 'reference') for key in materials},
                capabilities=list(caps), changes=sorted({effect for cap in caps.values() for effect in cap.get('changes', [])}),
                files=len(files), lines=len(path.read_text().splitlines()), valid=True)


CCS = Path(__file__).with_name('ccs')
LEGACY_CCS = CCS.with_name('capability_capsules')


def canonical_path(path):
    path = Path(path).resolve()
    if path.is_relative_to(LEGACY_CCS):
        return CCS / path.relative_to(LEGACY_CCS)
    return path


def declarations(root=CCS, *, include_nested=False, allow_overlay_aliases=False):
    """Walk the canonical capsule entry points, including enrolled directory aliases."""
    root = canonical_path(root)
    if not root.is_dir():
        return
    seen = set()
    folders = sorted(root.iterdir())
    if (root / 'cc.yaml').is_file():
        folders.insert(0, root)
        if include_nested:
            folders.extend(sorted(root.glob('components/*')))
    if include_nested:
        folders += sorted(root.glob('*/components/*'))
    for folder in folders:
        if folder.is_symlink():
            target = folder.resolve()
            if allow_overlay_aliases and target.is_file():
                continue  # Explicit Planner overlays may also link the Atlas metadata.
            if not target.is_dir() or (target.parent != root and not allow_overlay_aliases):
                raise ValueError(f'Invalid capsule directory link: {folder}')
        path = folder / 'cc.yaml'
        if not path.is_file():
            continue
        if path.is_symlink():
            raise ValueError(f'Invalid capsule declaration link: {path}')
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            yield path


def remember_source(seen, cc, folder, *, pin=None):
    """Keep one source per ID, deferring exact copies to their verified qualified pin."""
    if pin is not None:
        _check_qualified_overlap(cc, folder, pin)
        return False
    path = Path(folder).resolve()
    if cc not in seen:
        seen[cc] = path
        return True
    if seen[cc] != path:
        raise ValueError(f'Duplicate capsule ID: {cc}')
    return False


def _check_qualified_overlap(cc, installed, pin):
    """An installed source can share an explicit qualification only for the same release."""
    from .final_binding import release_digest

    if (canonical_path(installed) != Path(pin['folder'])
            and release_digest(installed) != pin['release']):
        raise ValueError(f'Installed capsule {cc} differs from its qualified release pin')


def capsule_rows(root=None):
    rows = []
    ids = set()
    for path in declarations(CCS if root is None else root, include_nested=True):
        declaration = load(path)
        if declaration['id'] in ids:
            raise ValueError(f"Duplicate capsule ID: {declaration['id']}")
        ids.add(declaration['id'])
        rows.append(capsule_row(path, declaration, tree_files(path.parent)))
    return rows


def format_capsules(rows, plain=False):
    lines = ['ID                          VERSION BINDING        FILES YAML VALID', '─' * 99]
    for row in rows:
        lines.extend(wrap(f"{row['id']:27} {row['version']:7} {row['binding']:14} "
                          f"{row['files']:5} {row['lines']:4} ✓ valid"))
        lines.extend(wrap('capabilities: ' + (', '.join(row['capabilities']) or '·'), '  '))
        lines.extend(wrap('materials: ' + (', '.join(f'{k} ({v})' for k, v in row.get('materials', {}).items()) or '·'), '  '))
        lines.extend(wrap('changes: ' + (', '.join(row['changes']) or '·'), '  '))
    lines.extend(wrap(f"{len(rows)} capsules · {sum(len(r['capabilities']) for r in rows)} capabilities · "
                      f"{sum(r['lines'] for r in rows)} lines of cc.yaml · 0 adapters"))
    return '\n'.join(paint(line, plain) for line in lines)
