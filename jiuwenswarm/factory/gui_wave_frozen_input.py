"""Host custody for the contract-pinned CUDA operation profile."""
from contextlib import ExitStack
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

from . import intent_compiler, node_contract, requirements
from .store import NotFound, Store, encoded


RESOURCE = 'cuda-op-profile'
NODE = 'inspect_engine'
ROLE = 'benchmark_spec'
LIMIT = intent_compiler.FULL_DOCUMENT_MAX_BYTES
_HOST = {'by': 'wave_executor', 'module': __name__}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path, limit, *, optional=False):
    if optional and not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError('Frozen profile source is missing or is not a regular file')
    try:
        with path.open('rb') as source:
            data = source.read(limit + 1)
    except OSError as exc:
        raise ValueError('Frozen profile source is unreadable') from exc
    if not data or len(data) > limit:
        raise ValueError('Frozen profile source is empty or exceeds its byte budget')
    return data


def _matches(pin, digest, size):
    return (isinstance(pin, dict) and pin.get('sha256') == digest
            and type(pin.get('size')) is int and pin['size'] == size and not pin.get('mutable'))


def uses_profile(node):
    return (node.get('node_id') == NODE and node.get('kind') == 'inspect'
            and any(row.get('from') == f'contract:{RESOURCE}' for row in node.get('inputs', ())))


def _check_pins(intent, planned, digest, size):
    inspection = node_contract.node(node_contract.from_contract(planned), NODE) or {}
    if not uses_profile(inspection) or not _matches(planned.get('inputs', {}).get(RESOURCE), digest, size):
        raise ValueError('Planner inspection lacks the exact frozen profile input pin')
    plan_resources = planned.get('extensions', {}).get('factory.workspace-resources', {}).get('resources', [])
    for resources in (requirements.workspace_resources_info(intent), plan_resources):
        matches = [row for row in resources if row.get('id') == RESOURCE]
        if (len(matches) != 1 or matches[0].get('kind') != 'document' or matches[0].get('role') != ROLE
                or not _matches(matches[0], digest, size)):
            raise ValueError('Frozen profile differs from the Intent or Planner workspace pin')


def _check_historical(old, native, chunks_sha):
    if not isinstance(old, dict) or old.get('doc_id') != RESOURCE:
        raise ValueError('Historical receipt names a different frozen profile')
    if chunks_sha is None:
        if old != {key: native[key] for key in ('doc_id', 'ground_sha256', 'text_sha256')}:
            raise ValueError('Historical receipt pins a different inline Intent snapshot')
        return
    ids = old.get('read_chunks')
    ranges = old.get('read_byte_ranges', [])
    if (old.keys() - {'doc_id', 'chunks_sha256', 'read_chunks', 'read_byte_ranges'}
            or old.get('chunks_sha256') != chunks_sha or not isinstance(ids, list) or not ids
            or any(not isinstance(cid, str) or not re.fullmatch(r'C[1-9][0-9]*', cid) for cid in ids)
            or not isinstance(ranges, list) or any(
                not isinstance(span, list) or len(span) != 2 or any(type(pos) is not int for pos in span)
                or not 0 <= span[0] < span[1] <= native['size_bytes'] for span in ranges)):
        raise ValueError('Historical receipt pins different Intent chunks or has invalid read state')


@dataclass(frozen=True)
class FrozenProfile:
    intent_id: str
    checkpoint: str
    data: bytes = field(repr=False)
    receipt: bytes = field(repr=False)
    historical_receipt: bytes | None = field(repr=False)
    sources: tuple = field(repr=False)


def prepare_profile(profile_path, intent_dir, intent_contract, planned_contract, *, source_checkpoint,
                    reread_legacy=False, ontology_dir=None):
    """Validate admitted profile pins and obtain the exact native receipt without writing source files.

    The launcher supplies its trusted source/lifecycle checkpoint. On apply, prepare again under the
    same lease that protects that checkpoint, then pass the approved preview checkpoint to retain_profile.
    """
    work = Path(intent_dir).absolute()
    if (not intent_compiler.INTENT_ID.fullmatch(work.name)
            or not isinstance(source_checkpoint, str) or not source_checkpoint):
        raise ValueError('Frozen profile needs an Intent run ID and a source checkpoint')

    docs = work / 'extracted_docs'
    specs = (
        (Path(profile_path).absolute(), LIMIT, False),
        (work / 'ground.yaml', 2 * 1024 * 1024, False),
        (docs / f'{RESOURCE}.chunks.json', 8 * LIMIT, True),
        (docs / f'{RESOURCE}.full-read.json', 4096, True),
        (docs / f'{RESOURCE}.read.json', LIMIT, True),
    )
    contents = tuple(_read(path, limit, optional=optional) for path, limit, optional in specs)
    data, ground, chunks, retained, historical = contents
    digest = _sha(data)
    _check_pins(intent_contract, planned_contract, digest, len(data))
    if retained is None and (historical is None or not reread_legacy):
        raise ValueError('Frozen profile requires a full native Intent read')

    try:
        text, receipt = intent_compiler.read_full_document(work, RESOURCE, max_bytes=LIMIT, ontology_dir=ontology_dir)
        native = intent_compiler.verify_full_document_receipt(receipt, RESOURCE, data)
        old = json.loads(historical) if historical is not None else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Native Intent read does not verify the frozen profile') from exc
    chunks_sha = _sha(chunks) if chunks is not None else None
    if (text.encode('utf-8') != data or native['role'] != ROLE or native['ground_sha256'] != _sha(ground)
            or native.get('chunks_sha256') != chunks_sha or (retained is not None and retained != receipt)):
        raise ValueError('Frozen profile read differs from its pinned Intent snapshot')
    if historical is not None:
        _check_historical(old, native, chunks_sha)

    pins = tuple(_sha(item) if item is not None else None for item in contents)
    sources = tuple((*spec, pin) for spec, pin in zip(specs, pins, strict=True))
    checkpoint = _sha(encoded([work.name, source_checkpoint, pins, _sha(receipt),
                               requirements.contract_digest(intent_contract)['canonical_sha256'],
                               requirements.contract_digest(planned_contract)['canonical_sha256']]).encode('utf-8'))
    return FrozenProfile(work.name, checkpoint, data, receipt, historical, sources)


def retain_profile(store: Store, task_id: str, profile: FrozenProfile, *, expected_checkpoint: str):
    """Atomically retain the profile and read evidence and return immutable Factory references."""
    if profile.checkpoint != expected_checkpoint:
        raise ValueError('Frozen profile checkpoint changed')
    if (store.get_task(task_id).get('operator_labels') or {}).get('source_intent_id') != profile.intent_id:
        raise ValueError('Frozen profile belongs to a different Intent run')
    for path, limit, optional, expected in profile.sources:
        current = _read(path, limit, optional=optional)
        if (_sha(current) if current is not None else None) != expected:
            raise ValueError('Frozen profile source changed after preparation')

    digest, read_digest = _sha(profile.data), _sha(profile.receipt)
    observation_id = f'host-intent-full-read:{profile.checkpoint}'
    values = dict(key=RESOURCE, consumer_node_id=NODE, intent_id=profile.intent_id, checkpoint=profile.checkpoint,
                  sha256=digest, bytes=len(profile.data), intent_read_sha256=read_digest,
                  artifact_id=f'frozen-cuda-op-profile:{digest}', intent_read_artifact_id=f'intent-profile-read:{read_digest}')
    artifacts = [(values['artifact_id'], profile.data, 'text/markdown'),
                 (values['intent_read_artifact_id'], profile.receipt, 'application/json')]
    if profile.historical_receipt is not None:
        old_id = f'intent-profile-read:{_sha(profile.historical_receipt)}'
        values['historical_read_artifact_id'] = old_id
        artifacts.append((old_id, profile.historical_receipt, 'application/json'))
    links = [artifact_id for artifact_id, _, _ in artifacts]
    with ExitStack() as staged:
        register = [staged.enter_context(store.stage_artifact(
            task_id, artifact_id, data, media, None, expected=(_sha(data), len(data)),
        )) for artifact_id, data, media in artifacts]
        with store._transaction():
            for save, (_, data, media) in zip(register, artifacts, strict=True):
                artifact = save()
                if (artifact['media_type'] != media or artifact['producer_attempt'] is not None
                        or artifact['size'] != len(data) or not artifact['complete']):
                    raise ValueError('Existing frozen profile artifact metadata differs from its pin')
            try:
                row = store.read(task_id, observation_id)
            except NotFound:
                store._insert('observations', dict(
                    obs_id=observation_id, task_id=task_id, kind='operator_input', values=values, source_artifacts=links,
                    host_run=_HOST, error={}, confidence=None, created=time.time(),
                    limitations='Full native read of pinned Intent input. No measurement was performed.',
                ))
            else:
                if (row.get('kind') != 'operator_input' or row.get('host_run') != _HOST
                        or row.get('values') != values or row.get('source_artifacts') != links):
                    raise ValueError('Existing frozen profile evidence differs from its immutable references')
    return dict(values, observation_id=observation_id)
