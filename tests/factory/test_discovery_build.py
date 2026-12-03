"""Exercise standalone Factory candidate jobs through the pinned finding and native CCv2 path."""
import json
from hashlib import sha1
from pathlib import Path
import subprocess
import zipfile
from io import BytesIO

import pytest

from jiuwenswarm.factory import capsule_swarm, discovery_build


RUN = 'discovery-fixture'
LANE = 'Weight formats'
REV = 'a' * 40
HEADER = 'format.py'
BLOB = 'b' * 40
CC = 'fixture.binary_header'


def finding(root, owner=None):
    decision = 'upgrade' if owner else 'new'
    result = {
        'proposal': {'source_path': HEADER, 'line': 2, 'mechanism': 'Parse a binary header'},
        'review': {'decision': decision, 'existing_cc': owner},
        'source_reference': {'blob': BLOB},
    }
    job = {'id': RUN, 'status': 'completed', 'repo': 'https://github.com/example/fixture',
           'revision': REV, 'lanes': [{'name': LANE, 'status': 'completed', 'result': result}]}
    db = capsule_swarm._db(root)
    with db:
        db.execute('INSERT INTO runs VALUES (?,?,?)', (RUN, 1, json.dumps(job)))
    db.close()


def test_duplicate_start_reuses_the_same_launch_and_interruption_can_retry(tmp_path, monkeypatch):
    finding(tmp_path)
    launches = []
    monkeypatch.setattr(discovery_build, '_launch', lambda root, job, finding: launches.append(job.copy()))
    first = discovery_build.start(tmp_path, RUN, LANE)
    assert discovery_build.status(tmp_path, RUN, LANE) == first
    assert discovery_build.start(tmp_path, RUN, LANE) == first
    assert len(launches) == 1
    assert first['status'] == 'queued' and not first['admitted']
    expired = dict(first, deadline=0)
    discovery_build._persist(tmp_path, expired)
    assert discovery_build.status(tmp_path, RUN, LANE)['status'] == 'interrupted'
    second = discovery_build.start(tmp_path, RUN, LANE)
    assert second['job_id'] == first['job_id'] and second['attempt'] == 2
    assert len(launches) == 2
    discovery_build._persist(tmp_path, dict(first, status='failed'))
    assert discovery_build.status(tmp_path, RUN, LANE) == second
    with pytest.raises(KeyError, match='Unknown'):
        discovery_build.artifact(tmp_path, RUN, LANE, '../candidate_ccstore')


@pytest.mark.parametrize('large', [False, True])
def test_source_pin_preserves_the_format_declarations_and_cited_line(tmp_path, monkeypatch, large):
    head = 'import struct\nMAGIC = b"EXP"\nHEADER_STRUCT = struct.Struct("<3sH")\n'
    raw = (head + ('# filler ' + 'x' * 200 + '\n') * (300 if large else 100) + 'def unpack(data): ...\n').encode()
    line = len(raw.splitlines())
    monkeypatch.setattr(capsule_swarm, '_sources', lambda root, repo, rev: (root, rev, {HEADER: BLOB}))
    monkeypatch.setattr(capsule_swarm, '_git', lambda *args: str(len(raw)).encode() if '-s' in args else raw)
    source = {'repo': 'https://github.com/example/fixture', 'revision': REV, 'file': HEADER, 'line': line}
    pinned, excerpts = discovery_build._source(tmp_path, source, {'source_reference': {'blob': BLOB}})
    assert pinned['blob'] == BLOB and pinned['line'] == line
    assert len(excerpts) == (2 if large else 1)
    assert excerpts[0]['first_line'] == 1 and 'HEADER_STRUCT' in excerpts[0]['text']
    assert excerpts[-1]['last_line'] == line and 'def unpack(data)' in excerpts[-1]['text']
    assert len('\n'.join(excerpt['text'] for excerpt in excerpts).encode()) < 24000


def test_source_retry_uses_only_a_cache_matching_the_recorded_git_blob(tmp_path, monkeypatch):
    raw = b'MAGIC = b"EXP"\n'
    blob = sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
    fetches = []

    def sources(directory, repo, rev):
        fetches.append(rev)
        return directory, rev, {HEADER: blob}

    monkeypatch.setattr(capsule_swarm, '_sources', sources)
    monkeypatch.setattr(capsule_swarm, '_git', lambda *args: str(len(raw)).encode() if '-s' in args else raw)
    source = {'repo': 'https://github.com/example/fixture', 'revision': REV, 'file': HEADER, 'line': 1}
    cached = tmp_path / 'source.blob'
    finding = {'source_reference': {'blob': blob, 'path': HEADER, 'revision': REV, 'line': 1}}
    first = discovery_build._source(tmp_path, source, finding, cached)
    assert discovery_build._source(tmp_path, source, finding, cached) == first
    assert fetches == [REV]
    cached.write_bytes(b'not the source')
    assert discovery_build._source(tmp_path, source, finding, cached) == first
    assert fetches == [REV, REV] and cached.read_bytes() == raw


@pytest.mark.parametrize('upgrade,broken', [(False, False), (True, False), (False, True)])
def test_standalone_build_seals_and_checks_a_binary_validator(tmp_path, monkeypatch, upgrade, broken):
    sandbox = Path('/usr/bin/bwrap')
    if not sandbox.is_file() or subprocess.run([str(sandbox), '--unshare-all', '--ro-bind', '/usr', '/usr',
                                               '--ro-bind', '/lib', '/lib', '--ro-bind', '/lib64', '/lib64',
                                               '/usr/bin/true'], capture_output=True).returncode:
        pytest.skip('requires working Bubblewrap namespaces')
    owner = 'factory.evidence' if upgrade else None
    finding(tmp_path, owner)
    raw = b'# fixed binary header\nMAGIC = b"FX"\n'
    monkeypatch.setattr(capsule_swarm, '_sources', lambda root, repo, rev: (root, rev, {HEADER: BLOB}))
    monkeypatch.setattr(capsule_swarm, '_git', lambda *args: str(len(raw)).encode() if '-s' in args else raw)
    header = {'format': '<2sB', 'values': [{'hex': '4658'}, 0]}
    cases = [
        {'name': 'zero', 'argument': {'struct': header}, 'expected': {'valid': True, 'number': 0}, 'kind': 'accept'},
        {'name': 'max', 'argument': {'hex': '4658ff'}, 'expected': {'valid': True, 'number': 255}, 'kind': 'accept'},
        {'name': 'truncated', 'argument': {'struct': header, 'length_edit': 'truncate_last'},
         'expected': {'valid': False}, 'kind': 'reject'},
        *[{'name': name, 'argument': {'hex': data}, 'expected': {'valid': False}, 'kind': 'reject'}
          for name, data in [('magic', '585801'), ('extra', '46580100'), ('nonhex', 'gah')]],
    ]
    sessions = []

    async def runner(role, session, payload, timeout):
        sessions.append(session)
        assert payload['trace']['source']['blob'] == BLOB
        if role == 'independent_checker':
            proposal_cases = cases
            if upgrade and 'correction' not in payload:
                proposal_cases = [cases[0]] * (discovery_build.MAX_CASES + 1)
            if 'correction' in payload:
                assert str(discovery_build.MAX_CASES + 1) in payload['correction']['validation_error']
            return {'operation': 'validate_fixture_header', 'cases': proposal_cases, 'kind': 'binary_validator',
                    'rules': 'Accept the exact fixture header and reject malformed bytes.',
                    'interface': 'Decode hex and accept a three-byte FX header with one unsigned byte.'}
        assert role == 'native_actor' and 'cases' not in payload and 'correction' not in payload
        encoded = [discovery_build._fixture_argument(case['argument'])['hex'] for case in cases]
        assert all(sample not in payload['interface'] for sample in encoded if len(sample) > 3)
        return {'cc': owner or CC, 'description': 'Validate a binary fixture header', 'method': 'Check magic and length.',
                'python': '''
def validate(argument):
    try:
        blob = bytes.fromhex(argument['hex'])
    except (ValueError, TypeError, KeyError):
        return {'valid': False}
    if len(blob) != 3 or not blob.startswith(b'FX'):
        return {'valid': False}
    return {'valid': True, 'number': blob[2]}
''' if not broken else "def validate(argument):\n    return {'valid': True, 'number': 0}\n"}

    monkeypatch.setattr(discovery_build, '_launch', lambda root, job, finding:
                        discovery_build._run(root, job.copy(), finding, runner=runner))
    discovery_build.start(tmp_path, RUN, LANE)
    job = discovery_build.status(tmp_path, RUN, LANE)
    assert job['status'] == ('failed' if broken else 'candidate_ready'), job
    assert job['cc'] == (owner or CC) and not job['admitted']
    assert job['qualification']['status'] == ('failed' if broken else 'passed'), job['qualification']
    assert len({entry['receipt'] for entry in job['qualification']['checks']}) == len(cases)
    assert job['qualification']['checker_receipt']
    if broken:
        assert sum(not case['passed'] for case in job['qualification']['checks']) == 5
    assert len(set(sessions)) == (3 if upgrade else 2)
    bundle, media = discovery_build.artifact(tmp_path, RUN, LANE, 'bundle.zip')
    assert media == 'application/zip'
    with zipfile.ZipFile(BytesIO(bundle)) as archive:
        declaration = json.loads(archive.read('cc.yaml'))
        assert 'validate_fixture_header' in declaration['capabilities']
        assert ('plan_get' in declaration['capabilities']) == upgrade
        assert 'discovery_validate_fixture_header/actor/actor.py' in archive.namelist()
        roles = json.loads(archive.read(declaration['materials']['roles']['path']))
        assert roles['capabilities']['factory_check_validate_fixture_header']['for'] == 'checker'
        assert roles['materials']['discovery_validate_fixture_header_fixtures']['for'] == 'checker'
    assert bool(job['previous_release']) == upgrade
    records, media = discovery_build.artifact(tmp_path, RUN, LANE, 'records.json')
    assert media == 'application/json'
    metadata = json.loads(records)
    assert all(stage['backend'] == 'fixture_runner' for stage in metadata['stages'])
    assert metadata['qualification'] == job['qualification']
    if upgrade:
        attempt, = metadata['checker_schema_rejections']
        assert len(attempt['proposal']['cases']) == discovery_build.MAX_CASES + 1
