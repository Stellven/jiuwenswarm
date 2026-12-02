"""The Muse 2-bit worked example (muse-2bit-demo-r8): the generator reproduces the committed files and the
contract, its node contracts, the plan and the task pass the factory's own validators. No model, no host."""
import hashlib
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TASK_ID = 'muse-2bit-demo-r8'
CONTRACT = REPO / f'jiuwenswarm/factory/contracts/{TASK_ID}-rev9.json'
TASK = REPO / f'jiuwenswarm/factory/tasks/{TASK_ID}.json'
PLAN = REPO / f'jiuwenswarm/factory/tasks/{TASK_ID}.plan.json'


def generator():
    spec = importlib.util.spec_from_file_location('make_muse_2bit_demo_r8',
                                                  REPO / 'scripts/factory/make_muse_2bit_demo_r8.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generator_reproduces_the_committed_example():
    files = generator().outputs(REPO)
    assert set(files) == {CONTRACT, TASK, PLAN}
    for path, text in files.items():
        assert path.read_bytes() == text.encode('utf-8'), f'{path.name} differs from the generator output'


def test_generator_check_mode_is_clean():
    assert generator().main([str(REPO), '--check']) == 0


def test_contract_and_node_contracts_validate():
    from jiuwenswarm.factory import contract as contract_mod, contract_v2, node_contract
    contract = contract_mod.load_for_task(json.loads(TASK.read_bytes()), TASK_ID)
    assert contract['schema'] == 'factory.contract/2' and contract['contract_id'] == TASK_ID
    assert contract_v2.problems(contract) == []
    document = node_contract.from_contract(contract)
    assert node_contract.problems(document, contract) == []
    nodes = [n['node_id'] for n in document['nodes']]
    assert nodes == list(generator().NODES) and len(nodes) == 8
    for item in document['nodes']:
        assert node_contract.check_spec(item)['outputs'], item['node_id']


def test_plan_and_task_match_the_contract():
    from jiuwenswarm.factory import contract as contract_mod, node_contract, planner
    contract = contract_mod.load_for_task(json.loads(TASK.read_bytes()), TASK_ID)
    document = node_contract.from_contract(contract)
    plan = json.loads(PLAN.read_text(encoding='utf-8'))
    assert planner.check_plan(plan, document) == []
    task = json.loads(TASK.read_text(encoding='utf-8'))
    assert task['task_id'] == task['contract_id'] == TASK_ID and task['plan'] == PLAN.name
    assert task['objective'] == contract['purpose']
    assert contract_mod.load_for_task(task, TASK_ID)['contract_id'] == TASK_ID


def test_pinned_prompt_inputs_keep_their_bytes():
    contract = json.loads(CONTRACT.read_text(encoding='utf-8'))
    pinned = {name: pin for name, pin in contract['inputs'].items() if 'repo_path' in pin}
    assert {'prompt_512', 'prompt_2048', 'calibration_prompts'} <= set(pinned)
    for name, pin in pinned.items():
        data = (REPO / pin['repo_path']).read_bytes()
        assert len(data) == pin['size'] and hashlib.sha256(data).hexdigest() == pin['sha256'], name


def test_task_names_external_inputs_only_through_configured_roots():
    text = TASK.read_text(encoding='utf-8')
    for host_specific in ('/home/', '~/', '/tmp/', 'user2', 'muse-demo', 'tailbe236a'):
        assert host_specific not in text, host_specific
    task = json.loads(text)
    for name, entry in task['resources']['operator_inputs'].items():
        assert entry['path'].startswith('${FACTORY_') and entry['how'], name


def test_task_initializes_and_briefs_the_scheduler_in_a_scratch_home(tmp_path, monkeypatch):
    """The dry-run path of the example doc, minus the Codex turn: init, then the first scheduler brief."""
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.store import Store
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    # The real run needs a clean llama.cpp checkout at the pinned commit under agent-workspace/.
    monkeypatch.setattr(Controller, '_init_owned_source', lambda self, source: None)
    assert Controller(tmp_path).init_task(str(TASK)) == TASK_ID
    store = Store(tmp_path)
    assert [n['node_id'] for n in scheduler.next_work(store, TASK_ID)['to_finalize']] == ['pin_inputs']
    brief = scheduler.finalize_brief(store, TASK_ID, 'pin_inputs')
    assert brief['node_id'] == 'pin_inputs' and brief['preliminary'] and brief['plan']
