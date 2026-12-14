import json
from pathlib import Path
import sqlite3
import subprocess

import jsonschema
import pytest

from jiuwenswarm.factory import kernel_profile as kp, kernel_trace as trace


def context():
    return dict(candidate_id='one', target_profile='bluezone-sm89',
                gpu_uuid='GPU-8541770f-4028-4dfb-ae75-2bfa8452646f',
                **{f'{k}_sha256': 'a' * 64 for k in ('executable', 'parent', 'launch', 'model', 'workload')})


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'trace.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE TARGET_INFO_SESSION_START_TIME(utcEpochNs);
            INSERT INTO TARGET_INFO_SESSION_START_TIME VALUES(1000000);
            CREATE TABLE StringIds(id,value);
            INSERT INTO StringIds VALUES(1,'op<int>'),(2,'op<float>'),(3,'cudaGraphLaunch_v10000'),
             (4,'cudaLaunchKernelExC_v11060'),(5,'cudaStreamSynchronize_v3020'),(6,'prefill');
            CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL(start,end,demangledName,deviceId,globalPid,graphNodeId);
            INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES(1,100,6,0,0,0),(90,180,1,0,0,2),(120,190,2,0,0,0);
            CREATE TABLE CUPTI_ACTIVITY_KIND_RUNTIME(start,end,nameId,globalTid,returnValue);
            INSERT INTO CUPTI_ACTIVITY_KIND_RUNTIME VALUES(110,115,3,1,0),(189,195,4,1,0),
                (101,120,5,1,0),(198,199,3,16777216,0);
        """)
    db.close()
    return path


@pytest.fixture
def report(database):
    a = trace.analyze(database, (1000100, 0), (1000200, 100), 2)
    return dict(schema=kp.SCHEMA, requested_tier='tier3a', status='completed', context=context(),
                tier3a=a, tier3b={'status': 'not_requested'})


def test_overlap_boundaries_and_full_symbols(report):
    doc = kp.read(json.dumps(report).encode(), context())
    jsonschema.validate(doc, json.loads((Path(kp.__file__).parent / 'schemas/kernel-profile-1.schema.json').read_text()))
    a = doc['tier3a']
    assert [row['pct_of_decode'] for row in a['top_kernels']] == [80, 70]
    assert [row['name'] for row in a['top_kernels']] == ['op<int>', 'op<float>']
    assert a['gpu_busy_ms_per_tok'] == 45e-6 and a['launches_per_tok'] == 1
    assert a['launch_overhead_ms'] == 2.5e-6 and a['gpu_gap_ms_per_tok'] == 5e-6
    assert a['cuda_graph']['replay'] == 'observed' and a['cuda_graph']['capture'] == 'unknown'
    assert kp.summary(doc)['top_kernels'][0]['name'] == 'op<int>'


def test_rejects_wrong_scope_or_drift(database, report):
    with pytest.raises(ValueError, match='identity'):
        kp.validate(report, dict(context(), candidate_id='other'))
    with pytest.raises(ValueError, match='clock'):
        trace.analyze(database, (1000100, 0), (1000200, 5000), 2)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE CUPTI_ACTIVITY_KIND_KERNEL SET deviceId=1 WHERE demangledName=2')
    db.close()
    with pytest.raises(ValueError, match='ambiguous'):
        trace.analyze(database, (1000100, 0), (1000200, 100), 2)
    report['tier3a']['top_kernels'][0]['us_per_tok'] *= 2
    with pytest.raises(ValueError, match='inconsistent'):
        kp.validate(report)


@pytest.mark.parametrize('opts', [{'kernel_profile': 1}, {'finalists': True}, {'finalists': 5},
                                 {'profile_tier': 'off', 'kernel_profile': True}, {'command': '/unsafe'}])
def test_invalid_plan(opts):
    with pytest.raises(ValueError):
        kp.policy(opts)


def test_timeout_independent_of_score(monkeypatch, tmp_path):
    def timeout(*_):
        raise subprocess.TimeoutExpired('trace', 1)
    monkeypatch.setattr(kp, '_timing', timeout)
    payload = dict(n_predict=32)
    ctx = dict(context(), executable_sha256=kp.file_digest(__file__), workload_sha256=kp.digest(payload))
    existing = set(tmp_path.iterdir())
    result = kp.collect(ctx, 'auto', [__file__], dict(CUDA_VISIBLE_DEVICES=ctx['gpu_uuid']),
                        'http://127.0.0.2:5175', payload, workspace=tmp_path)
    assert result['status'] == 'failed' and result['tier3a']['reason'] == 'capture_timeout'
    assert set(tmp_path.iterdir()) == existing
