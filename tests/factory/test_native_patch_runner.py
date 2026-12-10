"""The native qualification policy survives resealing, restart and caller changes."""
import json
from pathlib import Path

import pytest

from jiuwenswarm.ccv2.ccv2 import CCError, Host


BUNDLE = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs/precision_lab'
IMAGE = 'sha256:' + 'a' * 64


def test_confined_release_keeps_its_runner_after_reseal_and_restart(tmp_path):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE, native_runner=('evaluate', IMAGE))
    assert host.prepare(host.release(release)[1]) == release
    host = Host(tmp_path)
    assert host.native_runner_for(release, 'evaluate') == IMAGE
    assert host.prepare(BUNDLE, native_runner=('evaluate', IMAGE)) == release
    with pytest.raises(CCError, match='execution policy'):
        host.prepare(host.release(release)[1], native_runner=('evaluate', 'sha256:' + 'b' * 64))
    wrong_image = host.call(release, 'evaluate', {}, native_runner_image='sha256:' + 'b' * 64)
    assert (wrong_image['state'], wrong_image['reason']) == ('blocked', 'DENIED')
    other = host.call(release, 'quantize', {}, grants=['process.exec'])
    assert (other['state'], other['reason']) == ('blocked', 'DENIED')
    with pytest.raises(CCError, match='restricted'):
        host.start(release, 'quantize', {})


def test_enrollment_leaves_an_existing_unrestricted_release_alone(tmp_path):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE)
    restricted = host.prepare(BUNDLE, native_runner=('evaluate', IMAGE))
    other_op = host.prepare(BUNDLE, native_runner=('quantize', IMAGE))
    other_image = host.prepare(BUNDLE, native_runner=('evaluate', 'sha256:' + 'b' * 64))
    assert len({release, restricted, other_op, other_image}) == 4
    assert host.native_runner_for(release, 'evaluate') is None
    assert host.native_runner_for(restricted, 'evaluate') == IMAGE


@pytest.mark.parametrize('change', ['remove', 'operation', 'image'])
def test_release_verification_rejects_changed_runner(tmp_path, change):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE, native_runner=('evaluate', IMAGE))
    path = tmp_path / 'releases' / release / 'manifest.json'
    manifest = json.loads(path.read_bytes())
    if change == 'remove':
        del manifest['native_runner']
    elif change == 'operation':
        manifest['native_runner']['operation'] = 'quantize'
    else:
        manifest['native_runner']['image'] = 'sha256:' + 'b' * 64
    path.write_text(json.dumps(manifest))
    with pytest.raises(CCError, match='Release index changed'):
        Host.verified_release(tmp_path, release)
    with pytest.raises(CCError, match='Release index changed'):
        host.native_runner_for(release, 'evaluate')
    row = host.call(release, 'evaluate', {}, grants=['process.exec'])
    assert (row['state'], row['reason']) == ('blocked', 'DIGEST_MISMATCH')


def test_legacy_unsealed_runner_requires_requalification(tmp_path):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE)
    (tmp_path / 'releases' / release / 'native-runner.json').write_text(
        json.dumps({'operation': 'evaluate', 'image': IMAGE}))
    with pytest.raises(CCError, match='requires requalification'):
        host.release(release)
