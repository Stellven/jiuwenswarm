"""Link a node verifier's evidence to a current, signed demo tool result."""

from ..node_check import signoffs


def sealed_output(host, task_id, node, output, refs, cc, capability):
    part = signoffs(host, task_id, node).get(cc) or {}
    receipts = [row for row in part.get('measurements', [])
                if row['output'] == output and row.get('refs') == refs and row.get('passed')
                and (row.get('verifier') or {}).get('capability') == capability]
    if not part.get('passed') or len(receipts) != 1:
        raise ValueError(f'{output} requires its current passed checker tool with the same evidence')
    receipt, = receipts
    artifact = receipt['verifier'].get('sealed_artifact')
    if not artifact or artifact not in receipt['source_artifacts']:
        raise ValueError(f'{output} has no sealed artifact from its checker tool')
    return dict(tool_check=receipt['obs_id'], evidence_ids=refs['evidence_ids'], artifacts=[artifact])
