from pathlib import Path

import pytest


@pytest.mark.parametrize('script', ['demos.py', 'drill_repair.py', 'make_muse_2bit_demo_r8.py'])
def test_demo_script_is_in_the_factory_image(script):
    ignore = Path(__file__).resolve().parents[2] / 'deploy/factory/Dockerfile.dockerignore'
    assert f'!scripts/factory/{script}' in ignore.read_text().splitlines()
