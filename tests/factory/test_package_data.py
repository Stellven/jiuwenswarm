"""Every data file the factory and the capsule runtime read at run time ships in the wheel: an installed image (the
studio) has no source tree to fall back on."""
import glob
import os
from pathlib import Path
import tomllib

PACKAGE = Path(__file__).resolve().parents[2] / 'jiuwenswarm'


def test_every_factory_data_file_is_package_data():
    patterns = tomllib.loads((PACKAGE.parent / 'pyproject.toml').read_text(encoding='utf-8'))[
        'tool']['setuptools']['package-data']['jiuwenswarm']
    packaged = {path.replace(os.sep, '/') for pattern in patterns
                for path in glob.glob(pattern, root_dir=PACKAGE, recursive=True)}
    # Hidden files (.cc-state seal records, .gitattributes) and caches are local state that seals ignore.
    data = [path.relative_to(PACKAGE).as_posix() for top in ('factory', 'ccv2') for path in (PACKAGE / top).rglob('*')
            if path.is_file() and path.suffix not in ('.py', '.pyc')
            and not any(part.startswith('.') or part == '__pycache__' for part in path.relative_to(PACKAGE).parts)]
    assert data and [path for path in data if path not in packaged] == []
