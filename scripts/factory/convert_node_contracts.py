"""Convert a v1 contract once, preserving each capsule tool and its policy.

Use --bind NODE=CC for nodes with no capsule tool and no single eligible CC.
A published file is kept intact by choosing a new destination filename.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path


def _seal(tool, named_port):
    from jiuwenswarm.factory.node_check import capsule_folder
    from jiuwenswarm.factory.node_contract import checker_seal_port
    from jiuwenswarm.ccv2.ccv2 import load
    cc, _, capability = tool.rpartition('.')
    declaration = load(capsule_folder(cc) / 'cc.yaml')
    checker_seal_port(declaration, capability, named_port)
    try:
        checker_seal_port(declaration, capability)
    except ValueError:
        return named_port
    return True


def convert(document, bindings=None):
    result = copy.deepcopy(document)
    extension = result.get('extensions', {}).get('factory.node-contracts', result)
    if extension.get('format') != 'factory.node-contracts/1':
        raise ValueError('Expected factory.node-contracts/1')
    bindings = bindings or {}
    for node in extension['nodes']:
        node_id = node['node_id']
        outputs = {o['name']: o for o in node['outputs']}
        entries = node.pop('verifiers')
        ccs = {}
        checked = set()
        for entry in entries:
            output = entry['output']
            if output not in outputs:
                raise ValueError(f'{node_id}: no output {output}')
            checked.add(output)
            if 'verifier' not in entry:
                if set(entry) - {'review', 'output'}:
                    raise ValueError(f'{node_id}/{output}: checker policy without a capability')
                continue
            tool = entry['verifier']
            cc = tool.rpartition('.')[0]
            policy = {k: v for k, v in entry.items() if k not in ('output', 'review', 'verifier')}
            policy['tool'] = tool
            policy['outputs'] = [output]
            if 'seal' in policy:
                policy['seal'] = _seal(tool, policy['seal'])
            bound = ccs.setdefault(cc, dict(cc=cc, checker={'tools': []}, outputs=[]))
            rows = bound['checker']['tools']
            if any(row['tool'] == tool and output in row['outputs'] for row in rows):
                raise ValueError(f'{node_id}/{output}: duplicate checker tool {tool}')
            rows.append(policy)
            if output not in bound['outputs']:
                bound['outputs'].append(output)
        if missing := {k for k, o in outputs.items() if o.get('required', True)} - checked:
            raise ValueError(f'{node_id}: required outputs lack a v1 check: {sorted(missing)}')
        work = node.get('work', {})
        bound = work.pop('bound_ccs', [])
        for cc in [*bound, *bindings.get(node_id, [])]:
            ccs.setdefault(cc, dict(cc=cc, checker={'tools': []}, outputs=list(outputs)))
        if not ccs:
            eligible = work.get('eligible_ccs', [])
            if len(eligible) != 1:
                raise ValueError(f'{node_id}: choose its responsible CC with --bind {node_id}=CC')
            cc, = eligible
            ccs[cc] = dict(cc=cc, checker={'tools': []}, outputs=list(outputs))
        rows = [row for bound in ccs.values() for row in bound['checker']['tools']]
        if work.get('capability') in {row['tool'] for row in rows}:
            del work['capability']
        node['ccs'] = list(ccs.values())
        semantic_outputs = {name for name, out in outputs.items() if out['kind'] == 'evidence' and out.get('criteria')}
        tool_outputs = {name for row in rows for name in row['outputs']}
        node['verifier'] = dict(review=bool(semantic_outputs - tool_outputs)
                                or any(e.get('review') for e in entries)
                                or any(o['kind'] == 'diff' for o in outputs.values()))

        def new_path(path):
            if path == 'work.bound_ccs':
                return 'ccs'
            if not path.startswith('verifiers.'):
                return path
            _, output, port, key = path.split('.')
            tools = [row for row in rows if output in row['outputs']]
            pinned = [row for row in tools if key in row.get('inputs', {})]
            if port != 'inputs' or len(pinned or tools) != 1:
                raise ValueError(f'{node_id}: ambiguous input path {path}')
            matched, = pinned or tools
            cc, _, cap = matched['tool'].rpartition('.')
            return f'ccs.{cc}.checker.tools.{output}.{cap}.inputs.{key}'

        for slot in node.get('slots', []):
            slot['at'] = new_path(slot['at'])
        if 'bounds' in node:
            node['bounds'] = {new_path(k): v for k, v in node['bounds'].items()}
    extension['format'] = 'factory.node-contracts/2'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--task', type=Path, action='append', default=[])
    parser.add_argument('--bind', action='append', default=[])
    args = parser.parse_args()
    bindings = {}
    for choice in args.bind:
        node, cc = choice.split('=', 1)
        bindings.setdefault(node, []).append(cc)
    original = args.source.read_bytes()
    converted = convert(json.loads(original), bindings)
    data = (json.dumps(converted, indent=1, allow_nan=False) + '\n').encode()
    updates = {}
    for task_path in args.task:
        source_text = task_path.read_text()
        task = json.loads(source_text)
        policy = task['constraints']
        if policy.get('contract_sha256') != hashlib.sha256(original).hexdigest():
            raise ValueError(f'{task_path}: task pin differs from source contract')
        if task['contract_id'] != converted['contract_id']:
            raise ValueError(f'{task_path}: different contract identity')
        policy.update(contract_revision=args.destination.stem, contract_sha256=hashlib.sha256(data).hexdigest())
        indent = len(source_text.splitlines()[1]) - len(source_text.splitlines()[1].lstrip())
        updates[task_path] = (json.dumps(task, indent=indent, allow_nan=False) + '\n').encode()
    if args.source != args.destination and args.destination.exists() and args.destination.read_bytes() != data:
        raise ValueError(f'{args.destination}: destination already contains a different contract')
    args.destination.write_bytes(data)
    for path, updated in updates.items():
        path.write_bytes(updated)


if __name__ == '__main__':
    main()
