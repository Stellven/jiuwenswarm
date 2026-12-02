"""The chat template renderer must be installed with the project."""
from pathlib import Path
import tomllib

from packaging.requirements import Requirement


def test_jinja2_is_a_direct_runtime_dependency_at_its_locked_version():
    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / 'pyproject.toml').read_text())['project']
    packages = tomllib.loads((root / 'uv.lock').read_text())['package']
    jinja, = [pkg for pkg in packages if pkg['name'] == 'jinja2']
    requirements = [Requirement(req) for req in project['dependencies']]
    assert Requirement(f'jinja2=={jinja["version"]}') in requirements
