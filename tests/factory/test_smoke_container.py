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


def test_factory_base_carries_java_tla2tools_and_node():
    text = (FACTORY / 'Dockerfile').read_text()
    base = text[text.index('AS base\n'):text.index('\nFROM base AS factory')]
    assert 'AS codex' not in text  # agents run in the studio image (the whole app), never in the factory image
    assert 'openjdk-17-jre-headless' in base
    assert re.search(r'^ARG TLA2TOOLS_VERSION=\d+\.\d+\.\d+$', text, re.M)
    assert re.search(r'^ARG TLA2TOOLS_SHA256=[0-9a-f]{64}$', text, re.M)
    assert 'ADD --chmod=0644 --checksum=sha256:${TLA2TOOLS_SHA256}' in base
    assert 'ENV FACTORY_TLA2TOOLS=/opt/tla/tla2tools.jar' in base
    assert 'COPY --from=node /usr/local/bin/node /usr/local/bin/node' in base
    # Heavy, stable layers first: the toolchain sits before the pip layer, the source is the last layer.
    assert base.index('FACTORY_TLA2TOOLS') < base.index('pip install')
    smoke = (FACTORY / 'smoke.sh').read_text()
    assert 'step toolchain in_image sh deploy/factory/smoke_toolchain.sh' in smoke
    assert 'python scripts/factory/smoke_scheduler.py' in smoke
    checks = yaml.safe_load((FACTORY / 'compose.smoke.yaml').read_text())['services']['checks']
    assert 'smoke_toolchain.sh' in checks['command'][-1] and 'smoke_scheduler.py' in checks['command'][-1]


def test_studio_image_is_pinned_labelled_mirror_free_and_serves_only_5175():
    text = (FACTORY / 'Dockerfile.studio').read_text()
    for arg in re.findall(r'^ARG \w+_IMAGE=(\S+)$', text, re.M):
        assert re.search(r'@sha256:[0-9a-f]{64}$', arg), arg
    final = text[text.rindex('\nFROM '):]
    assert final.startswith('\nFROM runtime AS studio')
    assert 'org.jiuwenswarm.factory="1"' in final and re.search(r'^USER studio$', final, re.M)
    assert re.findall(r'^EXPOSE (\d+)$', text, re.M) == ['5175'] and 'FRONTEND_PORT=5175' in final
    for mirror in ('tuna', 'npmmirror', 'aliyun', 'fonts-noto-cjk', 'playwright install'):
        assert mirror not in text, mirror
    assert re.search(r'^ARG PYPI_INDEX_URL=""$', text, re.M) and re.search(r'^ARG NPM_REGISTRY=""$', text, re.M)
    assert '--mount=type=cache,target=/root/.npm' in text and '--mount=type=cache,target=/root/.cache/uv' in text
    assert 'npm ci' in text and 'uv export --frozen' in text and '--require-hashes' in text
    ignore = [line.strip() for line in (FACTORY / 'Dockerfile.studio.dockerignore').read_text().splitlines()]
    assert '*' in ignore and '!uv.lock' in ignore and '**/node_modules/' in ignore
    studio = yaml.safe_load((FACTORY / 'compose.yaml').read_text())['services']['studio']
    assert studio['ports'] == ['127.0.0.1:5175:5175']
    assert studio['build']['dockerfile'] == 'deploy/factory/Dockerfile.studio' and studio['build']['target'] == 'studio'
    assert 'environment' not in studio, 'no secrets or keys in the environment'
    assert any(v.startswith('studio-codex:') and v.endswith('/subscription/codex-home') for v in studio['volumes'])


def test_studio_image_runs_the_factory_agents_and_its_tools():
    """The scheduler agent and node workers run in the studio (the whole app): it carries the Codex CLI they use,
    the planner's TLC (Java 17 and the pinned tla2tools.jar), the build toolchain and the Docker CLI, before the
    dependency venv so a lock change rebuilds none of them."""
    text = (FACTORY / 'Dockerfile.studio').read_text()
    runtime = text[text.index('AS runtime\n'):text.index('\nFROM runtime AS deps')]
    for needed in ('openjdk-17-jre-headless', 'build-essential', 'cmake', 'ninja-build', 'ccache',
                   'ADD --chmod=0644 --checksum=sha256:${TLA2TOOLS_SHA256}', 'ENV FACTORY_TLA2TOOLS=/opt/tla/tla2tools.jar',
                   'COPY --from=docker-cli /usr/local/bin/docker', '"@openai/codex@${CODEX_VERSION}"',
                   'ENV FACTORY_SCHEDULER_CODEX_BIN=/usr/local/bin/codex'):
        assert needed in runtime, needed
    factory = (FACTORY / 'Dockerfile').read_text()
    for arg in ('DOCKER_CLI_IMAGE', 'TLA2TOOLS_VERSION', 'TLA2TOOLS_SHA256'):  # the same pins in both images
        pin = re.compile(rf'^ARG {arg}=(\S+)$', re.M)
        assert pin.search(text).group(1) == pin.search(factory).group(1), arg
