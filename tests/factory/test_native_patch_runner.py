"""The native qualification policy survives resealing, restart and caller changes."""
from pathlib import Path

import pytest

from jiuwenswarm.ccv2.ccv2 import CCError, Host


BUNDLE = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs/precision_lab'
IMAGE = 'sha256:' + 'a' * 64


def test_confined_release_keeps_its_runner_after_reseal_and_restart(tmp_path):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE, native_runner=('evaluate', IMAGE))
    assert host.prepare(BUNDLE) == release
    host = Host(tmp_path)
    assert host.native_runner_for(release, 'evaluate') == IMAGE
    assert host.prepare(BUNDLE, native_runner=('evaluate', IMAGE)) == release
    with pytest.raises(CCError, match='different execution policy'):
        host.prepare(BUNDLE, native_runner=('evaluate', 'sha256:' + 'b' * 64))
    wrong_image = host.call(release, 'evaluate', {}, native_runner_image='sha256:' + 'b' * 64)
    assert (wrong_image['state'], wrong_image['reason']) == ('blocked', 'DENIED')
    other = host.call(release, 'quantize', {}, grants=['process.exec'])
    assert (other['state'], other['reason']) == ('blocked', 'DENIED')
    with pytest.raises(CCError, match='restricted'):
        host.start(release, 'quantize', {})


def test_enrollment_leaves_an_existing_unrestricted_release_alone(tmp_path):
    host = Host(tmp_path)
    release = host.prepare(BUNDLE)
    with pytest.raises(CCError, match='different execution policy'):
        host.prepare(BUNDLE, native_runner=('evaluate', IMAGE))
    assert host.native_runner_for(release, 'evaluate') is None
