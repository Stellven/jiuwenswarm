"""Tests for verified Nsight Systems kernel profile attachment in fresh_bluezone."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import fresh_bluezone


def _fresh(sha: str):
    return SimpleNamespace(identity={'seed': {'executable_sha256': sha}})


def test_seed_kernel_profile_optional_when_unset(monkeypatch):
    monkeypatch.delenv('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE', raising=False)
    assert fresh_bluezone._verified_seed_kernel_profile(_fresh('a' * 64)) == (None, None)


def test_seed_kernel_profile_verified_when_sha_matches(tmp_path, monkeypatch):
    sha = '2656f3fcd8ba4b26e0f49426187bac95b7e847d7a52d03c838c792af73b16388'
    kp = tmp_path / 'seed-kernel-profile.json'
    payload = {
        'schema': 'factory.kernel-profile/1',
        'profiler_tier': 'tier3a_nsys',
        'provenance': {'executable_sha256': sha, 'timing_source': 'nsys_decode_trace'},
        'top_kernels': [{'name': 'mul_mat_vec_q', 'pct_of_decode': 20.05}],
    }
    kp.write_text(json.dumps(payload), encoding='utf-8')
    monkeypatch.setenv('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE', str(kp))

    data, digest = fresh_bluezone._verified_seed_kernel_profile(_fresh(sha))
    assert data['profiler_tier'] == 'tier3a_nsys'
    assert len(digest) == 64


def test_seed_kernel_profile_rejects_mismatched_executable_sha(tmp_path, monkeypatch):
    kp = tmp_path / 'seed-kernel-profile.json'
    kp.write_text(json.dumps({
        'schema': 'factory.kernel-profile/1',
        'provenance': {'executable_sha256': '0' * 64},
    }), encoding='utf-8')
    monkeypatch.setenv('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE', str(kp))

    with pytest.raises(ValueError, match='executable_sha256 mismatch'):
        fresh_bluezone._verified_seed_kernel_profile(_fresh('f' * 64))
