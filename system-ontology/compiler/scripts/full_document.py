"""Bounded byte attestations for exact UTF-8 Intent workspace documents."""
import hashlib
import json
import re

import yaml

import ground_core as ground


FORMAT = 'intent.full-document-read/1'
MAX_BYTES = 32 * 1024
MAX_GROUND_BYTES = 2 * 1024 * 1024
MAX_CHUNKS_BYTES = 8 * MAX_BYTES


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _bounded(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ground.PreflightError('Expected a regular grounded document file')
    with path.open('rb') as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ground.PreflightError('Grounded document file exceeds its byte budget')
    return data


def _entry(container, doc_id):
    entries = [row for row in container['documents'] if row.get('id') == doc_id]
    if len(entries) != 1:
        raise ground.PreflightError('Expected exactly one grounded document and request pin')
    return entries[0]


def read(work, doc_id, limit):
    """Read from one bounded snapshot and return its receipt and exact text."""
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', doc_id) or not 0 < limit <= MAX_BYTES:
        raise ground.PreflightError('Full document read needs a logical ID and a valid byte budget')
    ground_bytes = _bounded(work / 'ground.yaml', MAX_GROUND_BYTES)
    packet = yaml.safe_load(ground_bytes)
    entry = _entry(packet['user_resources'], doc_id)
    pin = _entry(packet['request']['workspace_resources'], doc_id)
    if type(pin['size_bytes']) is not int or not 0 < pin['size_bytes'] <= limit:
        raise ground.PreflightError('Pinned document exceeds its byte budget or is empty')
    chunk_path = work / 'extracted_docs' / f'{doc_id}.chunks.json'
    chunked = entry['tier'] == 'chunked'
    chunk_bytes = _bounded(chunk_path, MAX_CHUNKS_BYTES) if chunked else None
    if not chunked and (entry['tier'] != 'inline' or chunk_path.exists() or chunk_path.is_symlink()):
        raise ground.PreflightError('Grounded document tier differs from its extraction')
    doc = ground.load_doc(work, doc_id, snapshot=(packet, chunk_bytes))
    if doc['doc_id'] != doc_id or doc['role'] != entry['role'] or entry['role'] != pin['role']:
        raise ground.PreflightError('Grounded document identity differs from its request pin')

    parts, index, offset = [], [], 0
    for chunk in doc['chunks']:
        text = chunk['text']
        end = offset + len(text)
        if chunk['char_range'] != [offset, end] or chunk['char_count'] != len(text) or not text:
            raise ground.PreflightError('Grounded document chunks do not cover contiguous characters')
        index.append({key: chunk[key] for key in ('chunk_id', 'locator', 'char_count', 'hard_signal_count')})
        parts.append(text)
        offset = end
    if chunked and (entry['chunk_file'] != f'extracted_docs/{chunk_path.name}' or entry['chunks_index'] != index
                    or len({item['chunk_id'] for item in index}) != len(index)):
        raise ground.PreflightError('Grounded document chunk index differs from its extraction')
    text = ''.join(parts) + doc.get('skipped_tail_text', '')
    data = text.encode('utf-8')
    if (doc['char_count'] != len(text) or entry['char_count'] != len(text)
            or (len(data), _sha(data)) != (pin['size_bytes'], pin['sha256'])):
        raise ground.PreflightError('Grounded text differs from the exact pinned document bytes')
    receipt = dict(schema=FORMAT, doc_id=doc_id, role=doc['role'], ground_sha256=_sha(ground_bytes),
                   text_sha256=pin['sha256'], size_bytes=len(data), char_count=len(text),
                   read_byte_ranges=[[0, len(data)]])
    if chunked:
        receipt['chunks_sha256'] = _sha(chunk_bytes)
    return receipt, text


def verified(work, doc_id):
    """Check a retained full-read receipt against the current ground and extraction."""
    try:
        receipt = _bounded(work / 'extracted_docs' / f'{doc_id}.full-read.json', 4096)
        expected, _ = read(work, doc_id, MAX_BYTES)
        return receipt == (json.dumps(expected) + '\n').encode('utf-8')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        return False
