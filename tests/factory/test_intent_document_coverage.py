"""Exercise frozen-document read receipts through the native compiler CLI."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

from jiuwenswarm.factory import ai_planner, requirements


COMPILER = Path(__file__).resolve().parents[2] / 'system-ontology' / 'compiler'
EXAMPLE = COMPILER / 'examples' / 'muse-nvfp4-preload'
DOC_ID = 'cuda-op-profile'


def _cli(*args):
    return subprocess.run([sys.executable, '-B', str(COMPILER / 'intent_compile.py'), *args],
                          capture_output=True, encoding='utf-8', check=False)


def _ground(work, profile, data):
    profile.write_bytes(data)
    grounded = _cli('ground', '--text', json.loads((EXAMPLE / 'request.json').read_text())['description'],
                    '--id', EXAMPLE.name, '--doc', f'{DOC_ID}:benchmark_spec={profile}', '--out-dir', str(work))
    assert grounded.returncode == 0, grounded.stdout + grounded.stderr
    shutil.copyfile(EXAMPLE / 'decision.yaml', work / 'decision.yaml')


def _read(work, *args):
    result = _cli('read-doc', '--work-dir', str(work), DOC_ID, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _verify(work, *, admitted):
    result = _cli('verify', '--work-dir', str(work))
    output = result.stdout + result.stderr
    if admitted:
        assert result.returncode == 0 and 'CONTRACT READY' in output, output
    else:
        assert result.returncode == 1 and '[INGESTION_GUARD]' in output, output


def _profile_text(size):
    title = '# CUDA profile\n\n'
    tail = '\nFinal observed timing\n'
    return title + 'a' * (size - len(title) - len(tail)) + tail


def test_overlapping_page_requires_exact_full_coverage(tmp_path):
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.md'
    data = _profile_text(12150).encode('utf-8')
    _ground(work, profile, data)
    docs = work / 'extracted_docs'
    chunks = json.loads((docs / f'{DOC_ID}.chunks.json').read_bytes())['chunks']
    assert len(chunks) == 2 and chunks[1]['char_range'][0] < 12000 < chunks[1]['char_range'][1]
    receipt = docs / f'{DOC_ID}.read.json'

    assert not receipt.exists()
    _verify(work, admitted=False)
    page = _read(work, '--offset', '0', '--limit', '12150')
    assert page == f'=== {DOC_ID} | chars 0-12000 of 12150 ===\n' + data[:12000].decode() + '\n'
    _verify(work, admitted=False)
    assert not (work / 'contract.yaml').exists()
    partial = json.loads(receipt.read_bytes())
    assert partial['read_chunks'] == ['C1']
    assert partial['read_byte_ranges'] == [[0, 12000]]
    receipt.write_text(json.dumps(dict(partial, read_chunks=['C1', 'C2'])), encoding='utf-8')
    _verify(work, admitted=False)

    _read(work, '--offset', '12001', '--limit', '149')
    _verify(work, admitted=False)
    _read(work, '--offset', '11999', '--limit', '3')
    _verify(work, admitted=True)
    full = json.loads(receipt.read_bytes())
    assert full['read_byte_ranges'] == [[0, len(data)]]
    assert full['read_chunks'] == ['C1', 'C2']
    contract_path = work / 'contract.yaml'
    contract = requirements.load(contract_path)
    pin = contract['workspace_resources']['documents'][0]
    assert (pin['id'], pin['size_bytes'], pin['sha256']) == (DOC_ID, len(data), hashlib.sha256(data).hexdigest())
    assert ai_planner.admit_contract(contract, raw_contract_yaml=contract_path.read_bytes())['admitted']

    del full['read_byte_ranges']
    receipt.write_text(json.dumps(full), encoding='utf-8')
    _verify(work, admitted=False)


def test_read_coverage_is_utf8_and_cannot_cross_snapshots(tmp_path):
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.md'
    original = _profile_text(12150).replace('a', 'é', 35)
    _ground(work, profile, original.encode('utf-8'))
    receipt = work / 'extracted_docs' / f'{DOC_ID}.read.json'
    _read(work, '--offset', '12000', '--limit', '150')
    old = json.loads(receipt.read_bytes())
    assert old['read_byte_ranges'] == [[len(original[:12000].encode()), len(original.encode())]]

    changed = original.replace('timing', 'result')
    _ground(work, profile, changed.encode('utf-8'))
    assert json.loads(receipt.read_bytes()) == old
    _verify(work, admitted=False)
    _read(work, '--offset', '0', '--limit', '12000')
    fresh = json.loads(receipt.read_bytes())
    assert fresh['chunks_sha256'] != old['chunks_sha256']
    assert fresh['read_byte_ranges'] == [[0, len(changed[:12000].encode())]]
    _verify(work, admitted=False)
    _read(work, '--chunk', 'C2')
    assert json.loads(receipt.read_bytes())['read_byte_ranges'] == [[0, len(changed.encode())]]
    _verify(work, admitted=True)

    _ground(work, profile, original.encode('utf-8'))
    _verify(work, admitted=False)


def test_historic_full_receipt_still_verifies(tmp_path):
    work = tmp_path / 'intent'
    _ground(work, tmp_path / 'profile.md', _profile_text(3719).encode('utf-8'))
    _read(work, '--offset', '0', '--limit', '3719')
    path = work / 'extracted_docs' / f'{DOC_ID}.read.json'
    legacy = json.loads(path.read_bytes())
    legacy.pop('read_byte_ranges', None)
    path.write_text(json.dumps(legacy), encoding='utf-8')
    _verify(work, admitted=True)
    assert json.loads(path.read_bytes()) == legacy
