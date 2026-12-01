"""The container smoke's files stay consistent: labels for cleanup, pinned bases, the allow-listed context."""
from pathlib import Path
import re

import yaml

FACTORY = Path(__file__).resolve().parents[2] / 'deploy' / 'factory'
SMOKE_LABELS = {'org.jiuwenswarm.factory': '1', 'org.jiuwenswarm.factory.smoke': '1'}


def test_every_smoke_compose_object_carries_the_cleanup_labels():
    compose = yaml.safe_load((FACTORY / 'compose.smoke.yaml').read_text())
    for name, service in compose['services'].items():
        assert service['labels'] == dict(SMOKE_LABELS, **{'org.jiuwenswarm.factory.task': 'container-smoke'}), name
        assert service['image'].startswith('${FACTORY_IMAGE'), name
        assert 'ports' not in service, f'{name}: the loopback publishes no host port'
    for kind in ('networks', 'volumes'):
        for name, value in compose[kind].items():
            assert value['labels'] == SMOKE_LABELS, f'{kind}/{name}'
    # No shared filesystem: the factory and the lab manager mount different volumes.
    mounts = {name: {v.split(':')[0] for v in service.get('volumes', [])} for name, service in compose['services'].items()}
    assert not mounts['factory'] & mounts['lab-manager']
    assert compose['services']['factory']['environment']['FACTORY_LAB_MANAGER_URL'].startswith('http://lab-manager:')


def test_dockerfile_bases_are_pinned_and_the_image_is_labelled_and_non_root():
    text = (FACTORY / 'Dockerfile').read_text()
    for arg in re.findall(r'^ARG \w+_IMAGE=(\S+)$', text, re.M):
        assert re.search(r'@sha256:[0-9a-f]{64}$', arg), arg
    final = text[text.rindex('\nFROM '):]
    assert final.startswith('\nFROM base AS factory'), 'the default target (last stage) is the factory'
    for label in ('org.opencontainers.image.source', 'org.opencontainers.image.revision', 'org.jiuwenswarm.factory'):
        assert label in final
    assert re.search(r'^USER factory$', final, re.M)
    assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in text and 'HEALTHCHECK' in text
    assert '--mount=type=cache,target=/root/.cache/pip' in text
    # The pip cache mount only helps when pip may use it.
    assert text.index('ENV PIP_NO_CACHE_DIR=1') > text.index('--mount=type=cache,target=/root/.cache/pip')


def test_the_build_context_is_an_allow_list_that_holds_the_smoke_scripts():
    lines = [line.strip() for line in (FACTORY / 'Dockerfile.dockerignore').read_text().splitlines()]
    assert lines[lines.index('*') - 1].startswith('#') and '*' in lines
    for path in ('!jiuwenswarm/factory/', '!tests/factory/', '!scripts/factory/smoke_*.py', '!jiuwenswarm/common/schema/'):
        assert path in lines
    assert 'deploy/factory/secrets/' in lines


def test_smoke_script_is_posix_and_cleans_up_by_label():
    text = (FACTORY / 'smoke.sh').read_text()
    assert text.startswith('#!/bin/sh\n') and 'set -eu' in text
    assert 'trap cleanup EXIT' in text and 'down -v --remove-orphans' in text
    assert 'org.jiuwenswarm.factory.smoke=1' in text and '--keep' in text
    assert '\r' not in text
