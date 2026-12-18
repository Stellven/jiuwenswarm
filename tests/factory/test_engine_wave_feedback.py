"""Exercise the measured GUI-to-RSI boundary without running an inference server."""
import hashlib
import json
from copy import deepcopy

import pytest

from jiuwenswarm.factory import engine_experiment_lab as lab, engine_wave_feedback as feedback


def test_stream_disagreement_returns_failed_measurement(monkeypatch):
    original = dict(tokens=[4, 2], text='test', stop_type='limit', prompt_tokens=6,
                    server_timings={'prompt_n': 6, 'predicted_per_second': 50},
                    tok_s=50, ttft_ms=1, itl_ms=[2])
    monkeypatch.setattr(lab, '_collect', lambda *args: deepcopy(original))
    monkeypatch.setattr(lab, '_fetch', lambda *args, **kwargs:
                        dict(stop=True, tokens=[4, 3], content='mismatch', stop_type='limit'))
    trial = lab._stream_sample('http://localhost:5175', dict(prompt='p', n_predict=2), None, 0)
    assert trial['server_tok_s'] == 50 and trial['tok_s'] == 500
    result = lab._compare({'x': [original] * 2}, {'x': [trial] * 2}, 2, '')
    assert not result['stable'] and not result['parity']
    assert result['mismatch']['x:0']['stream_disagrees']


def test_gui_lab_seed_binds_profile_and_retains_build_failure(tmp_path):
    gpu, winner = 'gpu', dict(id='candidate', head_tree='abc', decode_tok_s=43)
    device = dict(gpu=gpu, parity=True, decode_tok_s=42)
    row = dict(id='candidate', parity=True, decode_tok_s=43, gpu_results=dict(tier2=[device]))
    report = dict(schema='factory.bluezone-lab-report/1', wave_id='wave', target_profile='bluezone-sm89',
                  model=dict(sha256='model', kv={'k': 'f16', 'v': 'f16'}),
                  results=[row, dict(id='sibling', status='build_failed', error='compile failed')])
    tier = dict(id='candidate', wave_id='wave', executable_sha256='exe', results=[device], runtime={},
                delivery=dict(bundle_sha256='bundle'), samples={gpu: {'x': [dict(decode_tok_s=42)]}})
    (tmp_path / 'lab').mkdir()
    def write(name, doc):
        raw = json.dumps(doc).encode()
        (tmp_path / name).write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()
    pin = write('lab-report.json', report)
    write('wave-result.json', dict(wave_id='wave', status='completed', report_sha256=pin, winner=winner))
    write('lab/candidate-tier2.json', tier)
    cfg = dict(model_sha256='model', gpu_uuid=gpu, head_tree='abc', bundle_sha256='bundle')
    build = dict(head_tree='abc', executable_sha256='exe', runtime={})
    valid = feedback.read_wave(tmp_path, pin, build, cfg)
    assert valid['build_failed'][0]['reason'] == 'compile failed'
    assert valid['gpu']['decode_tok_s'] == 42 and valid['winner']['decode_tok_s'] == 43
    with pytest.raises(ValueError):
        feedback.read_wave(tmp_path, pin, build, dict(cfg, model_sha256='other'))
    write('lab/candidate-tier2.json', dict(tier, executable_sha256='other'))
    with pytest.raises(ValueError):
        feedback.read_wave(tmp_path, pin, build, cfg)
    write('lab-report.json', dict(report, wave_id='stale'))
    with pytest.raises(ValueError):
        feedback.read_wave(tmp_path, pin, build, cfg)
