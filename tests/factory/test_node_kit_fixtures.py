"""Local test capsules for contract admission and the CC/node loop."""
import json
import shutil
from pathlib import Path

import pytest
import yaml


def classify_capsule(folder):
    declaration_path = folder / 'cc.yaml'
    declaration = yaml.safe_load(declaration_path.read_text())
    materials = declaration.setdefault('materials', {})
    materials.update(validation={'path': 'CHECKER.md'}, roles={'path': 'roles.json'})
    declaration_path.write_text(yaml.safe_dump(declaration, sort_keys=False))
    (folder / 'CHECKER.md').write_text('Pass only when the fixture build meets its declared job. Halt on BAD.')
    (folder / 'roles.json').write_text(json.dumps({
        'format': 'factory-roles/2',
        'materials': {name: {'kind': 'reference', 'for': 'checker' if name == 'validation' else 'actor'}
                      for name in materials},
        'capabilities': {name: {'kind': 'tool', 'for': 'checker'} for name in declaration['capabilities']}
    }))


@pytest.fixture
def contract_capsules(tmp_path, monkeypatch):
    return install_contract_capsules(tmp_path, monkeypatch)


def install_contract_capsules(tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_check
    from test_node_check_binding import THING, VERIFY, PACK, PACK_VERIFY
    root = tmp_path / 'contract-capsules'
    for folder_name, cc, declaration, script in [('thing', 'test.build_thing', THING, VERIFY),
                                                  ('pack', 'test.pack_thing', PACK, PACK_VERIFY)]:
        folder = root / folder_name
        folder.mkdir(parents=True)
        (folder / 'cc.yaml').write_text(declaration)
        (folder / 'run.py').write_text(script)
        (folder / 'METHOD.md').write_text('Build the fixture')
        classify_capsule(folder)
    accuracy = root / 'paired_accuracy'
    shutil.copytree(node_check.capsule_folder('eval.paired_accuracy'), accuracy)
    classify_capsule(accuracy)
    locate = node_check.capsule_folder
    def lookup(cc, roots=None):
        if roots is None and (cc.startswith('test.') or cc == 'eval.paired_accuracy'):
            roots = [tmp_path / 'ccs', root]
        return locate(cc, roots)
    monkeypatch.setattr(node_check, 'capsule_folder', lookup)
    from jiuwenswarm.factory import scheduler_brief
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'factory'))
    return root


class RoleReviewer:
    identity = 'fixture reviewer'

    def __init__(self):
        self.packets = []

    def __call__(self, prompt, *, role, workspace):
        packet = json.loads(prompt.split('\n')[-1])
        self.packets.append(packet)
        if role == 'checker':
            return json.dumps(dict(verdict='pass', rules=[dict(rule=packet['rules'], status='pass',
                                                               evidence=packet['step_claim'])], findings=[]))
        return json.dumps(dict(verdict='pass', outputs=[dict(output=k, status='pass', evidence=k)
                                                        for k in packet['artifacts']], issues=[]))


def judge_candidate(checks, task, node_id, candidates):
    """Exercise start through both decision boundaries; return all the evidence needed by a done patch."""
    from jiuwenswarm.factory.taskgraph import plan_get
    graph = plan_get(checks.store, task)
    spec = next(n['check'] for n in graph['nodes'] if n['node_id'] == node_id)
    ids = []
    for cc in spec['ccs']:
        part = checks.start(task, node_id, 'cc:' + cc['cc'], candidates={k: candidates[k] for k in cc['outputs']},
                            step_claim=f'produced {cc["outputs"]}', background=False)
        assert part['passed'], part['reason']
        ids.append(part['obs_id'])
    evidence = {k: {p: v for p, v in entry.items() if p != 'verifier_inputs'} for k, entry in candidates.items()}
    verdict = checks.start(task, node_id, 'node', candidates=evidence, background=False)
    assert verdict['passed'], verdict['reason']
    return ids + [verdict['obs_id']], verdict


def check_diff(checks, task, checkout, *, node='integrate', cc='test.build_thing', background=False):
    return checks.start(task, node, 'cc:' + cc, candidates={'change': {'checkout': str(checkout)}},
                        step_claim='updated source', background=background)


def complete_diff(checks, task, checkout, node='integrate'):
    return judge_candidate(checks, task, node, {'change': {'checkout': str(checkout)}})
