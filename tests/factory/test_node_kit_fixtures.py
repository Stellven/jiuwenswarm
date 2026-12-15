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
            rules = [dict(rule=packet['rules'], status='pass', evidence=packet['step_claim'])]
            if packet.get('traces', {}).get('rule_evidence'):
                rules = source_rule_replies(packet)
            return json.dumps(dict(verdict='pass', rules=rules, findings=[]))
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


def judge_fixture_evidence(store, task_id, node_id, output, monkeypatch, sealed=None):
    """Run the closure protocol with synthetic measurements in place of the lab or capsule."""
    from jiuwenswarm.factory.final_binding import frozen_binding
    from jiuwenswarm.factory.node_check import NodeChecks

    checks = NodeChecks(store, reviewer=RoleReviewer())
    record = store.append_observation(task_id, dict(kind='measurement', values={'node_id': node_id}))
    candidates = {output: {'refs': {'evidence_ids': [record['obs_id']]}}}
    sealed_check = None

    def measure(task, node, context, entry, **inputs):
        nonlocal sealed_check
        assert entry['name'] == output and entry['kind'] == 'evidence'
        values = dict(node_id=node_id, output=output, kind='evidence', entry=entry, state='finished',
                      passed=True, outcome='pass', reason='Fixture measurement', decided_by='host_hook')
        artifacts = []
        if tool := entry.get('verifier'):
            owner, _, cap = tool.rpartition('.')
            release = frozen_binding(store, task_id, node_id)['releases'][owner]['release']
            values['verifier'] = dict(cc=owner, capability=cap, release=release)
            if entry.get('seal'):
                assert sealed is not None
                artifact = store.put_artifact(task_id, f'fixture-{node_id}-{output}', json.dumps(sealed).encode(),
                                              'application/json', None)
                artifacts.append(artifact['artifact_id'])
                values['verifier']['sealed_artifact'] = artifact['artifact_id']
        row = store.append_observation(task_id, dict(kind='node_check', values=values, source_artifacts=artifacts))
        if artifacts:
            sealed_check = row['obs_id']
        return {'obs_id': row['obs_id'], 'passed': True, 'outcome': 'pass', 'reason': values['reason']}

    with monkeypatch.context() as fixture:
        fixture.setattr(checks, '_measure', measure)
        ids, verdict = judge_candidate(checks, task_id, node_id, candidates)
    return ids, sealed_check or verdict['measurements'][0]['obs_id']


def check_diff(checks, task, checkout, *, node='integrate', cc='test.build_thing', background=False):
    return checks.start(task, node, 'cc:' + cc, candidates={'change': {'checkout': str(checkout)}},
                        step_claim='updated source', background=background)


def complete_diff(checks, task, checkout, node='integrate'):
    return judge_candidate(checks, task, node, {'change': {'checkout': str(checkout)}})


def source_rule_replies(packet):
    if 'rule_evidence' not in packet['traces']:
        # The original protocol needs to answer so the same fixture can expose
        # the old host behavior before the stronger judgment schema is installed.
        citations = sorted({ref for refs in packet['traces']['required_citations'].values() for ref in refs})
        return [dict(rule=number, status='pass', evidence='Reviewed the source scope', citations=citations)
                for number in ('1', '2')]
    from jiuwenswarm.factory.source_check_evidence import review_facts

    facts = review_facts(packet)
    replies = []
    for number, scopes in packet['traces']['rule_evidence'].items():
        citations = sorted({ref for item in scopes.values() for ref in item['citations']})
        replies.append(dict(rule=number, status='pass', evidence='Reviewed the submitted source scope',
                            citations=citations, judgment=dict(
                                scope={name: item['scope'] for name, item in scopes.items()},
                                facts={ref: facts[ref] for ref in citations})))
    return replies
