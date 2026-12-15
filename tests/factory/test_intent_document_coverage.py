"""Exercise frozen-document read receipts through the native compiler CLI."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from jiuwenswarm.factory import ai_planner, intent_compiler, requirements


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


def _digest(work, digest_path, quote):
    digest_path.write_text(json.dumps({
        'schema': 'intent.resource-digest/1', 'doc_id': DOC_ID, 'template': 'spec_constraints',
        'chunks_covered': ['C1'], 'items': [{
            'chunk_id': 'C1', 'locator': 'C1', 'category': 'method_claim',
            'statement': 'Read the source description.', 'verbatim_quote': quote,
        }],
    }), encoding='utf-8')
    return _cli('check-digest', '--work-dir', str(work), '--digest', str(digest_path))


def _verify(work, *flags, admitted):
    result = _cli('verify', '--work-dir', str(work), *flags)
    output = result.stdout + result.stderr
    if admitted:
        assert result.returncode == 0 and 'CONTRACT READY' in output, output
    else:
        assert result.returncode == 1 and '[INGESTION_GUARD]' in output, output
        assert not (work / 'contract.yaml').exists()


def _planner_admit(work, source_bytes):
    contract_path = work / 'contract.yaml'
    contract = requirements.load(contract_path)
    pin, = contract['workspace_resources']['documents']
    digest_bytes = source_bytes if pin['format'] == 'pdf' else source_bytes.replace(b'\r\n', b'\n')
    assert (pin['id'], pin['size_bytes'], pin['sha256']) == (
        DOC_ID, len(source_bytes), hashlib.sha256(digest_bytes).hexdigest(),
    )
    assert ai_planner.admit_contract(contract, raw_contract_yaml=contract_path.read_bytes())['admitted']


def _profile_text(size):
    title = '# CUDA profile\n\n'
    tail = '\nFinal observed timing\n'
    return title + 'a' * (size - len(title) - len(tail)) + tail


def _remove_document_pins(work):
    meta_path = work / 'meta.json'
    meta = json.loads(meta_path.read_bytes())
    meta.pop('document_pins', None)
    meta_path.write_text(json.dumps(meta), encoding='utf-8')


def test_stale_inline_entry_cannot_bypass_chunked_read(tmp_path):
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.md'
    ground_path = work / 'ground.yaml'
    _ground(work, profile, b'# Short profile\n\nSummary.\n')
    old_entry, = yaml.safe_load(ground_path.read_bytes())['user_resources']['documents']
    assert old_entry['tier'] == 'inline'

    source = _profile_text(3719).encode()
    _ground(work, profile, source)
    original = ground_path.read_bytes()
    packet = yaml.safe_load(original)
    assert packet['user_resources']['documents'][0]['tier'] == 'chunked'
    _verify(work, admitted=False)

    packet['user_resources']['documents'] = [old_entry]
    ground_path.write_text(yaml.safe_dump(packet), encoding='utf-8')
    _verify(work, admitted=False)
    _verify(work, '--allow-undigested-docs', admitted=False)
    result = _cli('read-doc', '--work-dir', str(work), DOC_ID)
    assert result.returncode == 1 and 'Short profile' not in result.stdout

    ground_path.write_bytes(original)
    _read(work, '--chunk', 'C1')
    _verify(work, admitted=True)
    _planner_admit(work, source)


@pytest.mark.parametrize('change', ['omitted', 'duplicate', 'extra', 'edited'])
def test_grounded_documents_must_match_current_request(tmp_path, change):
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.md'
    source = b'# CUDA profile\r\n\r\nSummary.\r\n'
    _ground(work, profile, source)
    ground_path = work / 'ground.yaml'
    packet = yaml.safe_load(ground_path.read_bytes())
    docs = packet['user_resources']['documents']
    if change == 'omitted':
        docs.clear()
    elif change == 'duplicate':
        docs.append(dict(docs[0]))
    elif change == 'extra':
        request_path = work / 'request.json'
        request = json.loads(request_path.read_bytes())
        del request['workspace_resources']
        request_path.write_text(json.dumps(request), encoding='utf-8')
    else:
        docs[0]['text'] = docs[0]['text'].replace('Summary', 'Changed')
        profile.unlink()
    ground_path.write_text(yaml.safe_dump(packet), encoding='utf-8')
    _verify(work, '--allow-undigested-docs', admitted=False)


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
    _planner_admit(work, data)

    (work / 'contract.yaml').unlink()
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

    (work / 'contract.yaml').unlink()
    _ground(work, profile, original.encode('utf-8'))
    _verify(work, admitted=False)


def test_indistinguishable_legacy_receipt_needs_fresh_coverage(tmp_path):
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.md'
    source = _profile_text(3719).encode('utf-8')
    _ground(work, profile, source)
    # Recreate the archived ground format and exact receipt schema. Before
    # byte ranges, both a one-character read and a full read wrote this record.
    ground_path = work / 'ground.yaml'
    packet = yaml.safe_load(ground_path.read_bytes())
    packet['user_resources']['documents'][0].pop('chunks_sha256', None)
    ground_path.write_text(yaml.safe_dump(packet), encoding='utf-8')
    _remove_document_pins(work)
    chunks_path = work / 'extracted_docs' / f'{DOC_ID}.chunks.json'
    path = chunks_path.with_name(f'{DOC_ID}.read.json')
    legacy = {'doc_id': DOC_ID, 'chunks_sha256': hashlib.sha256(chunks_path.read_bytes()).hexdigest(),
              'read_chunks': ['C1']}
    historic_bytes = json.dumps(legacy).encode('utf-8')
    path.write_bytes(historic_bytes)
    _verify(work, admitted=False)
    assert path.read_bytes() == historic_bytes

    profile.write_bytes(source.replace(b'timing', b'result'))
    read = _cli('read-doc', '--work-dir', str(work), DOC_ID, '--chunk', 'C1')
    assert read.returncode == 1 and 'source no longer matches' in read.stderr
    assert path.read_bytes() == historic_bytes
    profile.write_bytes(source)

    _read(work, '--offset', '0', '--limit', '1')
    partial = json.loads(path.read_bytes())
    assert partial['read_byte_ranges'] == [[0, 1]] and partial['read_chunks'] == []
    assert partial['legacy_read_observation'] == legacy
    _verify(work, admitted=False)

    _read(work, '--offset', '1', '--limit', '3718')
    _verify(work, admitted=True)
    assert json.loads(path.read_bytes())['legacy_read_observation'] == legacy
    _planner_admit(work, source)


def _pdf(text, rectangle_width=20):
    # One-page PDF with a visible rectangle and a WinAnsi text stream.
    stream = b'36 650 %d 20 re f\n' % rectangle_width
    stream += b'BT /F1 12 Tf 36 700 Td (' + text.encode('cp1252') + b') Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources '
        b'<< /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
        b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
    ]
    pdf = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b'%d 0 obj\n' % i + obj + b'\nendobj\n'
    xref = len(pdf)
    pdf += b'xref\n0 6\n0000000000 65535 f \n'
    pdf += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    return pdf + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref


@pytest.mark.parametrize('ext', ['md', 'txt', 'pdf'])
def test_historical_inline_document_can_be_verified(tmp_path, ext):
    work = tmp_path / 'intent'
    profile = tmp_path / f'profile.{ext}'
    if ext == 'pdf':
        pytest.importorskip('pypdf')
        source = _pdf('CUDA profile summary')
    else:
        newline = '\r\n' if ext == 'md' else '\r'
        source = f'# CUDA profile{newline}{newline}Résumé.{newline}'.encode()
    _ground(work, profile, source)
    profile.unlink()
    _verify(work, admitted=True)
    _planner_admit(work, source)
    contract = (work / 'contract.yaml').read_bytes()
    (work / 'contract.yaml').unlink()

    _remove_document_pins(work)
    if ext == 'pdf':
        # Archived task directories may omit meta.json but keep the source manifest.
        (work / 'meta.json').unlink()
        (work / profile.name).write_bytes(source)
        task = {'resources': {'documents': [{'id': DOC_ID, 'path': profile.name, 'role': 'benchmark_spec'}]}}
        (work / 'task.json').write_text(json.dumps(task), encoding='utf-8')
    elif ext == 'txt':
        profile.write_bytes(source)
    assert 'inline full text' in _read(work)
    _verify(work, admitted=True)
    assert (work / 'contract.yaml').read_bytes() == contract


def test_historical_inline_preset_reuses_its_source_manifest(tmp_path):
    pytest.importorskip('pypdf')
    preset = 'muse-nvfp4-task-input-demo'
    work = tmp_path / 'intent'
    status = intent_compiler.materialize_preset(preset, work, ontology_dir=COMPILER.parent)
    assert status['state'] == 'succeeded', status
    assert (work / 'contract.yaml').read_bytes() == (COMPILER / 'examples' / preset / 'contract.yaml').read_bytes()


@pytest.mark.parametrize('receipt_kind', ['read', 'receipt'], ids=['read-doc', 'check-digest'])
def test_pdf_receipt_requires_current_source_pin_even_with_identical_extraction(tmp_path, receipt_kind):
    pytest.importorskip('pypdf')
    work = tmp_path / 'intent'
    profile = tmp_path / 'profile.pdf'
    quote = 'Observed CUDA profile'
    body = quote + ' ' + 'a' * 3680
    original = _pdf(body, rectangle_width=20)
    changed = _pdf(body, rectangle_width=90)
    old_sha = hashlib.sha256(original).hexdigest()
    new_sha = hashlib.sha256(changed).hexdigest()
    assert new_sha != old_sha and len(changed) == len(original)

    def record_receipt():
        if receipt_kind == 'read':
            assert body in _read(work, '--chunk', 'C1')
        else:
            result = _digest(work, tmp_path / 'digest.json', quote)
            assert result.returncode == 0 and 'DIGEST OK' in result.stdout, result.stdout + result.stderr

    _ground(work, profile, original)
    chunks_path = work / 'extracted_docs' / f'{DOC_ID}.chunks.json'
    chunks = chunks_path.read_bytes()
    receipt_path = chunks_path.with_name(f'{DOC_ID}.{receipt_kind}.json')
    record_receipt()
    old_receipt = receipt_path.read_bytes()

    _ground(work, profile, original)
    assert receipt_path.read_bytes() == old_receipt
    _verify(work, admitted=True)
    _planner_admit(work, original)
    (work / 'contract.yaml').unlink()

    _ground(work, profile, changed)
    request = json.loads((work / 'request.json').read_bytes())
    assert request['workspace_resources']['documents'][0]['sha256'] == new_sha
    assert chunks_path.read_bytes() == chunks
    assert receipt_path.read_bytes() == old_receipt
    _verify(work, admitted=False)
    assert json.loads(old_receipt)['source_sha256'] == old_sha

    if receipt_kind == 'read':
        _read(work, '--offset', '0', '--limit', '1')
        partial = json.loads(receipt_path.read_bytes())
        assert partial['read_byte_ranges'] == [[0, 1]]
        assert partial['read_chunks'] == []
        _verify(work, admitted=False)

    record_receipt()
    fresh = json.loads(receipt_path.read_bytes())
    assert fresh['source_sha256'] == new_sha
    assert fresh['chunks_sha256'] == hashlib.sha256(chunks).hexdigest()
    _verify(work, admitted=True)
    _planner_admit(work, changed)

    (work / 'contract.yaml').unlink()
    del fresh['source_sha256']
    receipt_path.write_text(json.dumps(fresh), encoding='utf-8')
    _verify(work, admitted=False)


@pytest.mark.parametrize('ext', ['md', 'txt', 'pdf'])
def test_extraction_cannot_be_replaced_under_original_source_pin(tmp_path, ext):
    work = tmp_path / 'intent'
    profile = tmp_path / f'profile.{ext}'
    if ext == 'pdf':
        pytest.importorskip('pypdf')
        source = _pdf('original café ' + 'a' * 3680)
    else:
        source = _profile_text(3719).replace('CUDA profile\n', 'original café\r\n').encode('utf-8')
    _ground(work, profile, source)
    chunks_path = work / 'extracted_docs' / f'{DOC_ID}.chunks.json'
    receipt_path = chunks_path.with_name(f'{DOC_ID}.read.json')
    original = chunks_path.read_bytes()
    assert b'original caf\xc3\xa9' in original
    _read(work, '--chunk', 'C1')
    original_receipt = receipt_path.read_bytes()

    edited = original.replace('café'.encode(), 'cafê'.encode())
    chunks_path.write_bytes(edited)
    _verify(work, admitted=False)
    reread = _cli('read-doc', '--work-dir', str(work), DOC_ID, '--chunk', 'C1')
    assert reread.returncode == 1 and 'cafê' not in reread.stdout, reread.stdout[:300] + reread.stderr
    assert receipt_path.read_bytes() == original_receipt
    digest = _digest(work, tmp_path / 'digest.json', 'original cafê')
    assert digest.returncode == 1 and 'extraction differs from the grounded source' in digest.stdout
    assert not chunks_path.with_name(f'{DOC_ID}.receipt.json').exists()
    bypass = _cli('verify', '--work-dir', str(work), '--allow-undigested-docs')
    assert bypass.returncode == 1 and '[INGESTION_GUARD]' in bypass.stdout

    reread_receipt = dict(json.loads(original_receipt), chunks_sha256=hashlib.sha256(edited).hexdigest())
    receipt_path.write_text(json.dumps(reread_receipt), encoding='utf-8')
    _verify(work, admitted=False)

    chunks_path.unlink()
    _verify(work, admitted=False)
    chunks_path.write_bytes(original)
    receipt_path.write_bytes(original_receipt)
    profile.unlink()
    _verify(work, admitted=True)
    _planner_admit(work, source)
