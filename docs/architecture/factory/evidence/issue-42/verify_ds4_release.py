"""Verify Issue #42's portable join, optionally replaying its sealed native capsule."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


EVIDENCE = Path(__file__).resolve().parent


def read(name):
    return json.loads((EVIDENCE / name).read_text(encoding='utf-8'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def same_value(left, right):
    return type(left) is type(right) and left == right


def verify_records():
    proof, dispatch = read('ds4-new-capsule.json'), read('ds4-dispatch.json')
    manifest = EVIDENCE / 'ds4-release-manifest.json'
    for field in ('task_id', 'node_id', 'request_id', 'registration_id', 'cc', 'release'):
        assert proof[field] == dispatch[field], field
    assert sha(manifest.read_bytes()) == proof['release']
    declaration = json.loads(manifest.read_bytes())['declaration']
    assert declaration['id'] == proof['cc'] and declaration['version'] == proof['version']
    assert proof['previous_release'] is None
    assert proof['qualification']['verification_ids'] == [proof['qualification_id']]
    assert proof['qualification']['verdict'] == 'eligible'
    assert proof['hold_recorded'] and proof['hold_cleared']
    assert dispatch['binding_digest'] == dispatch['actor_catalog_dispatch_digest']
    assert dispatch['actor_kit']['release'] == proof['release']
    assert dispatch['actor_kit']['capabilities'] == proof['qualification']['capabilities']
    assert dispatch['checker_only_replay_rejected']
    assert sum(proof['by_suite'].values()) == sum(proof['native_receipt_counts'].values())
    roles = {item['stage'] for item in proof['stage_record_ids'] if item['backend'] == 'jiuwen'}
    assert roles == {'checker_author', 'actor_author', 'qualifier'}
    assert len({item['session_id'] for item in proof['stage_record_ids']}) == len(roles)
    for mutant in proof['negative_controls']:
        assert mutant['passed'] and not same_value(mutant['expected'], mutant['actual'])
    for case, observed in zip(proof['unseen_observed'], dispatch['bound_native_calls'], strict=True):
        assert case['operation'] == observed['operation'] and case['argument'] == observed['argument']
        assert same_value(case['expected'], observed['expected'])
        assert same_value(case['expected'], observed['actual']) and observed['state'] == 'succeeded'
    return proof, dispatch


def verify_source(checkout, source):
    blob = subprocess.check_output(['git', '-C', str(checkout), 'show',
                                    f"{source['revision']}:{source['file']}"])
    assert sha(blob) == source['sha256']
    anchor = source['excerpt']
    excerpt = b''.join(blob.splitlines(keepends=True)[anchor['first_line'] - 1:anchor['last_line']])
    assert sha(excerpt) == anchor['sha256']


def replay(bundle, proof, dispatch):
    sys.path.insert(0, str(EVIDENCE.parents[4]))
    from jiuwenswarm.ccv2.ccv2 import Host

    with TemporaryDirectory(prefix='ds4-issue42-') as temp:
        workspace = Path(temp)
        if bundle.is_file():
            manifest = read('ds4-release-manifest.json')
            expected = {row['path']: row for row in manifest['files']}
            stage = workspace / 'capsule'
            stage.mkdir()
            with ZipFile(bundle) as archive:
                names = archive.namelist()
                assert len(names) == len(expected) and set(names) == set(expected)
                for name, row in expected.items():
                    assert Path(name).name == name and name not in ('.', '..')
                    assert archive.getinfo(name).file_size == row['size']
                    contents = archive.read(name)
                    assert sha(contents) == row['sha256'], name
                    (stage / name).write_bytes(contents)
            bundle = stage
        host = Host(workspace / 'ccstore', session_grants=['process.exec'], python=sys.executable)
        release = host.prepare(bundle)
        assert release == proof['release']
        for row in dispatch['bound_native_calls']:
            invocation = host.call(release, row['operation'], {'argument': row['argument']})
            assert invocation['state'] == 'succeeded'
            assert same_value(invocation['outputs']['result'], row['expected'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capsule', type=Path, nargs='?', const=EVIDENCE / 'ds4-kv-snapshot-budget-1.0.1.zip',
                        help='repeat the native calls with the included ZIP or a supplied sealed bundle')
    parser.add_argument('--source', type=Path, help='verify the upstream Git blob and excerpt')
    args = parser.parse_args()
    proof, dispatch = verify_records()
    outcomes = ['portable evidence and seal verified']
    if args.source:
        verify_source(args.source, proof['source'])
        outcomes.append('source pin verified')
    if args.capsule:
        replay(args.capsule, proof, dispatch)
        outcomes.append('sealed native calls matched')
    print('; '.join(outcomes))


if __name__ == '__main__':
    main()
