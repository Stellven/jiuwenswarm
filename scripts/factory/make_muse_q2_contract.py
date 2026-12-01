"""Regenerate the task pin and plan for the authored Muse Q2 TTFT contract."""
import argparse
import hashlib
import json
from pathlib import Path


TASK_ID = 'muse-q2-ttft'
CONTRACT_ID = f'{TASK_ID}-v2'
REVISION = f'{CONTRACT_ID}-rev2'


def outputs(root):
    factory = root / 'jiuwenswarm/factory'
    data = (factory / 'contracts' / f'{REVISION}.json').read_bytes()
    contract = json.loads(data)
    extension = contract['extensions']['factory.node-contracts']
    if (contract['contract_id'], contract['version'], extension['format']) != (
            CONTRACT_ID, 2, 'factory.node-contracts/2'):
        raise ValueError(f'{REVISION}: unexpected contract identity or node contract format')
    for name, pin in contract['inputs'].items():
        if 'repo_path' in pin:
            content = (root / pin['repo_path']).read_bytes()
            if len(content) != pin['size'] or hashlib.sha256(content).hexdigest() != pin['sha256']:
                raise ValueError(f'{REVISION}: input {name} does not match its pin')
    task_path = factory / 'tasks' / f'{TASK_ID}.json'
    task = json.loads(task_path.read_bytes())
    if (task['task_id'], task['contract_id'], task['plan']) != (TASK_ID, CONTRACT_ID, f'{TASK_ID}.plan.json'):
        raise ValueError(f'{task_path}: unexpected task, contract or plan identity')
    digest = hashlib.sha256(data).hexdigest()
    if task['constraints']['contract_revision'] == REVISION and task['constraints']['contract_sha256'] != digest:
        raise ValueError(f'{REVISION} is pinned. Publish changed contract bytes under a new revision.')
    task['constraints'].update(contract_revision=REVISION, contract_sha256=digest)
    selected = set(task['resources']['capsules'])
    for node in extension['nodes']:
        for bound in node['ccs']:
            if bound['cc'] not in selected:
                raise ValueError(f'{node["node_id"]}: CC {bound["cc"]} is outside the task selection')
            for row in bound['checker']['tools']:
                if row['tool'].rpartition('.')[0] != bound['cc']:
                    raise ValueError(f'{node["node_id"]}: checker tool {row["tool"]} belongs to another CC')
    plan = dict(format='factory.plan/1', planner=f'hand-written demo plan ({TASK_ID})', nodes=[
        dict(node_id=node['node_id'], node_contract=node['node_id'], depends_on=node.get('predecessors', []),
             title=node['objective']) for node in extension['nodes']])
    return {task_path: json.dumps(task, indent=2) + '\n',
            factory / 'tasks' / task['plan']: json.dumps(plan, indent=1) + '\n'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, nargs='?', default=Path(__file__).resolve().parents[2])
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    stale = False
    for path, content in outputs(args.root).items():
        if path.is_file() and path.read_bytes() == content.encode():
            continue
        stale = True
        if not args.check:
            path.write_text(content, encoding='utf-8')
        print(('stale: ' if args.check else 'wrote: ') + str(path.relative_to(args.root)))
    return int(args.check and stale)


if __name__ == '__main__':
    raise SystemExit(main())
