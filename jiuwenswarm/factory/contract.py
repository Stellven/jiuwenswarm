"""Versioned greedy-continuation contracts. Freezing is an operator action."""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows: read-only viewers (story, monitor, demo board) only; writers need POSIX
    fcntl = None
import json
import os
from pathlib import Path
import re
import tempfile
from datetime import datetime, timezone

CONTRACTS = Path(__file__).parent / 'contracts'
OUTCOMES = {'ok', 'config_rejected', 'measurement_failed', 'candidate_failed',
            'wrong_target', 'bad_digest', 'cancelled', 'upload_pending'}


class ContractFrozen(ValueError):
    pass


class Contract(dict):
    path: Path


def read_snapshot(contract_id):
    """Read contract bytes for evidence display or export."""
    path = Path(contract_id)
    if '/' not in str(contract_id) and not str(contract_id).endswith('.json'):
        if not re.fullmatch(r'[A-Za-z0-9_-]+', str(contract_id)):
            raise ValueError('Invalid contract identifier')
        path = CONTRACTS / (str(contract_id) + '.json')
        if not path.exists():  # contracts that ship with an extension package (extensions.register_contract_dir)
            from .extensions import contract_dirs
            path = next((Path(d) / path.name for d in contract_dirs() if (Path(d) / path.name).exists()), path)
    result = Contract(json.loads(path.read_text(encoding='utf-8')))
    result.path = path.resolve()
    return result


def load(contract_id):
    result = read_snapshot(contract_id)
    from .node_contract import V1_CONVERSION_REQUIRED, from_contract, uses_v1
    if uses_v1(from_contract(result)):
        raise ValueError(V1_CONVERSION_REQUIRED)
    if result.get('schema') == 'factory.contract/2':
        from .contract_v2 import validate as validate_v2
        validate_v2(result)
        return result
    # Format-1 contracts name the model file relative to the host home (``~/models/...``).
    model = result.get('model')
    if isinstance(model, dict) and isinstance(model.get('path'), str):
        model['path'] = os.path.expanduser(model['path'])
    if result.get('adapter') == 'factory-experiment-v1':
        from .experiments import validate_contract
        validate_contract(result)
        return result
    if result.get('adapter') == 'strata-prefill-scoped-v1':
        from .prefill_workbench import validate_contract
        validate_contract(result)
        return result
    if result.get('adapter') in {'strata-benchmark-v1','strata-benchmark-v2','strata-benchmark-v3','strata-benchmark-v4','strata-benchmark-v5','strata-construction-v1'}:
        from .benchmark import validate_contract
        validate_contract(result)
        return result
    if result.get('adapter') == 'llama-server-v1':
        from .llama_adapter import validate_contract
        validate_contract(result)
        return result
    if result.get('adapter') == 'strata-v1':
        from .engine_adapters import validate_contract
        validate_contract(result)
        return result
    if result['version'] < 1 or result['tolerance'] != 'byte-identical stdout':
        raise ValueError('Unsupported contract version or tolerance')
    return result


def load_for_task(task, requested_id):
    """Resolve the approved file and its internal identifier to the same contract."""
    contract = _task_contract(task, requested_id, load)
    constraints = task.get('constraints')
    if isinstance(constraints, dict) and constraints.get('contract_sha256') and not constraints.get('contract_revision'):
        from .contract_v2 import file_sha256
        if file_sha256(contract.path) != constraints['contract_sha256']:
            raise ValueError('The pinned task contract changed')
    return contract


def read_task_snapshot(task, requested_id):
    """Read the as-pinned contract for historical evidence."""
    return _task_contract(task, requested_id, read_snapshot)


def _task_contract(task, requested_id, reader):
    approved = task.get('contract_id')
    constraints = task.get('constraints')
    constraints = constraints if isinstance(constraints, dict) else {}
    revision = constraints.get('contract_revision')
    result = reader(revision or approved or requested_id)
    if approved and requested_id not in {approved, result['contract_id']}:
        raise ValueError('Lab contract must match the task')
    if revision:
        from .contract_v2 import file_sha256
        if result['contract_id'] != approved or file_sha256(result.path) != constraints.get('contract_sha256'):
            raise ValueError('The pinned contract revision changed')
    return result


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def reference_info(contract):
    return contract.get('reference') or dict(contract.get('reference_image', {}),
                                            stdout_sha256=None, frozen_at=None, run_ref=None)


def freeze(path, reference_run):
    """Write the reference once, under a process lock; return the frozen contract."""
    path = Path(path)
    if '/' not in str(path) and path.suffix != '.json':
        raise ValueError('freeze requires an explicit contract path')
    contract = load(path)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = load(contract.path)
        if reference_info(current).get('stdout_sha256') is not None:
            raise ContractFrozen('Contract is frozen; create a version+1 contract file')
        if (reference_run.get('execution_outcome') != 'ok' or
                reference_run.get('evidence_completeness') != 'complete' or
                reference_run.get('image_id') != reference_info(current).get('image_id')):
            raise ValueError('Reference requires a successful complete run of the pinned reference image')
        sha = reference_run.get('stdout_sha256', '')
        if not re.fullmatch(r'[a-f0-9]{64}', sha):
            raise ValueError('Reference stdout SHA256 is required')
        current['reference'] = reference_info(current)
        current['reference'].update(stdout_sha256=sha,
            frozen_at=datetime.now(timezone.utc).isoformat(), run_ref=reference_run['run_ref'])
        # Keep the file's own (unexpanded) model path; only the reference is written.
        atomic_json(current.path, dict(current, model=json.loads(current.path.read_text()).get('model')))
        contract.clear()
        contract.update(current)
        return contract


def evaluate(contract, run):
    outcome = run.get('execution_outcome', 'measurement_failed')
    if outcome not in OUTCOMES:
        raise ValueError('Unknown execution outcome')
    complete = run.get('evidence_completeness') == 'complete'
    details = dict(run.get('details', {}))
    correctness = 'not_evaluated'
    reference = reference_info(contract).get('stdout_sha256')
    if outcome == 'ok' and complete and reference and run.get('stdout_sha256'):
        correctness = 'pass' if reference == run['stdout_sha256'] else 'fail'
        if correctness == 'fail':
            outcome = 'candidate_failed'
    elif outcome == 'ok':
        details['unscored_reason'] = 'reference_unfrozen' if not reference else 'incomplete_evidence'
    return dict(execution_outcome=outcome, correctness=correctness,
                evidence_completeness='complete' if complete else 'partial', details=details)
