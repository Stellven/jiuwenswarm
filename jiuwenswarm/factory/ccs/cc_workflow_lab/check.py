"""Reconcile every package total and failure or recompute the declared workflow costs."""
import json
import sys
from workflow import analyze_receipts, design_workflow


RULES = {'analyze_receipts': 'package_failures', 'design_workflow': 'workflow_costs'}


def reconstruct(operation, source, product):
    if operation == 'analyze_receipts':
        for row in source['spec']['receipts']:
            if not {'state', 'completeness'} <= row.keys():
                raise KeyError('receipt state and completeness')
        return {'result': analyze_receipts(source['spec'])}
    return {'result': design_workflow(source['spec'])}


def check(inputs):
    row = dict(name='check_inputs', stage='native CC execution')
    try:
        operation = inputs['operation']
        if operation not in RULES:
            raise ValueError(f'unsupported product operation {operation!r}')
        row['name'] = RULES[operation]
        source, product = inputs['source'], inputs['product']
        if not isinstance(source, dict) or not isinstance(product, dict):
            raise ValueError('source and product must be objects')
        expected = reconstruct(operation, source, product)
        if json.dumps(expected, sort_keys=True, allow_nan=False) != json.dumps(product, sort_keys=True, allow_nan=False):
            raise ValueError(f'{operation} product differs from reconstructed evidence')
        row.update(status='pass', detail=f'{operation} product matches its sources')
    except (KeyError, OSError, ModuleNotFoundError) as exc:
        row.update(status='inconclusive', missing_tool=f'required input or tool: {exc}', detail=str(exc))
    except (ValueError, TypeError, IndexError, OverflowError, AttributeError) as exc:
        row.update(status='fail', detail=str(exc))
    return dict(done=row['status'] == 'pass', checks=[row])


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    print(json.dumps(dict(outcome='ok', outputs=check(packet['inputs'])), allow_nan=False))
