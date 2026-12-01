"""Host checks for the R10 dispatch experiment's admitted evidence ports."""

from ..contract import load_for_task
from ..extensions import NOT_HANDLED, register
from .checker_evidence import sealed_output


def pin_inputs(host, task, refs):
    task_id = task['task_id']
    contract = load_for_task(task, task['contract_id'])
    expected = contract['extensions']['muse.r10-dispatch']['parent_reference']['sha256']
    ids = (refs or {}).get('evidence_ids') or []
    artifacts = set()
    for evidence_id in ids:
        record = host.read(task_id, evidence_id)
        if record.get('artifact_id') == 'prior-aqbc_parent':
            artifacts.add(record['artifact_id'])
        if record.get('kind') == 'operator_input':
            values = record['values']
            artifact = values.get('artifact_id')
            if values.get('key') == 'aqbc_parent' and artifact in record['source_artifacts']:
                artifacts.add(artifact)
    if len(artifacts) != 1:
        raise ValueError('Cite one operator-imported AQBC parent reference')
    artifact, = artifacts
    if host.read_artifact(task_id, artifact)['sha256'] != expected:
        raise ValueError('The AQBC parent reference differs from the frozen contract digest')
    return dict(evidence_ids=ids, artifacts=[artifact])


def host_check(host, task, _config, node, entry, refs):
    output = entry['name']
    checkpoint = task['constraints']['dispatch_checkpoint']
    if not node.get('node_contract'):
        return NOT_HANDLED
    if output == 'pinned_inputs':
        return pin_inputs(host, task, refs)
    if output in {checkpoint['output'], 'fixture_evidence'}:
        capability = 'trace_dispatch' if output == checkpoint['output'] else 'verify_candidate'
        return sealed_output(host, task['task_id'], node, output, refs, 'engine.gpu_kernel_lab', capability)
    return NOT_HANDLED


register('host_check', 'muse_r10_dispatch', host_check)
