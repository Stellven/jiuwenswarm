"""Regenerate the Muse 2-bit worked example: contract, task and plan of muse-2bit-demo-r8.

The contract (jiuwenswarm/factory/contracts/muse-2bit-demo-r8-rev9.json) holds the authored objectives: eight node
contracts the scheduler agent finalizes one at a time. This script checks it (identity, revision, the eight
nodes, the capsule checker tools and the prompt pins against the bytes in ops/spark/prompts/muse), derives
the plan from the contract's nodes and writes the task from the definition below. It reads nothing else, so
it runs in a clean checkout and loads no model.

    python scripts/factory/make_muse_2bit_demo_r8.py [ROOT]          # rewrite the three files
    python scripts/factory/make_muse_2bit_demo_r8.py [ROOT] --check  # exit 1 if any file would change

Paths in the task are "${FACTORY_*}" references that the factory resolves when it loads the task
(jiuwenswarm.factory.config.expand_sources). Everything under FACTORY_MUSE_DEMO, FACTORY_MUSE_SPIKES and
FACTORY_MUSE_CAPS is an operator input from an earlier run (pins, linked packs, replay receipts, lab logs);
docs/architecture/factory/EXAMPLE-MUSE-2BIT.md lists each one and what it must contain.
"""
import hashlib
import json
import sys
from pathlib import Path

TASK_ID = 'muse-2bit-demo-r8'
REVISION = 9
REVISION_KEY = f'{TASK_ID}-rev{REVISION}'
NODES = ('pin_inputs', 'ingest_nvfp4', 'wire_expert_scales', 'build_base_engine', 'requant_2bit',
         'size_prefill_batch', 'build_image', 'deliver_to_lab')
# Provenance of the two replayed production steps (original capped_runner attempts and producer commits).
CONVERT = dict(job_id='1a040f7126cb485581b3b317932290f4', producer='6eeca78bd8c74744b8d6bc04b9eaf151dc089195')
QUANTIZE = dict(job_id='b117d0f1e0e3428ebba1b7c681277d8b', producer='cd8937e4f2bdd85f2a3a1e165ea73bc0df32f46f')
REPLAY = ('The two full weight production steps already ran twice. Verify their recorded outputs '
          'with read-only manifest, shard size and header census checks. Record the original job and '
          'duration separately from the verification time. All other work runs in this demo.')
PACK_STEM = 'Muse-Spark-Open-816B-A42B'
LLAMA_BASE = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
DEMO = '${FACTORY_MUSE_DEMO}'
MODELS = '${FACTORY_MODELS}/muse-spark-open'


def first_shard(pack):
    return f'{pack}/{PACK_STEM}-{pack}-00001-of-00011.gguf'


def operator_input(path, how, results=None):
    entry = dict(path=path, how=how)
    if results:
        entry['results'] = results
    return entry


HISTORICAL_PREFILL = ('Historical matched Q2_K E0 buffer measurement used to calibrate the estimate. '
                      'Verify on the fresh mixed pack.')

# Everything in the task except task_id, objective (the contract's purpose), contract_id and plan.
TASK = {
    'constraints': {
        'owned_checkout_only': True,
        'contract_immutable': True,
        'local_commits_in_owned_checkout': True,
        'local_commits': True,
        'push_or_publish': False,
        'model_runs': True,
        'model_execution': 'Use capped_runner for production replays, builds and every model load. '
                           'Every load requires the machine gate, 96 GiB cap and operator approval.',
        'build_jobs': 'Builds use at most resources.build_jobs parallel jobs (the box is shared). '
                      'Capsule checker tools that compile take jobs of at most 4.',
        'pack_integrity': 'The recipe checker streams the live source members to verify their SHA-256. '
                          'Replay and header census checks use the original manifest. Checkpoint shard digests '
                          'come from the hub download metadata.',
        'agent_tools': "Codex's own shell cannot start on this machine (its sandbox needs user namespaces the box "
                       'does not allow). Read, edit and commit the owned checkout with factory.source_workbench '
                       '(read, edit, write, localcommit); run everything else with capsule capabilities and '
                       'factory.capped_runner. Do not retry the shell.',
        'operator_records': 'The operator imports a few inputs as records of kind operator_input (the checkpoint '
                            'digests from the hub download metadata, the earlier lab measurements) and records a '
                            'host_reading at each run start (free disk, available memory, the cgroup now and the '
                            'memory cap policy). Capped runs end with host records of kind capped_run. Find them '
                            'with factory.evidence.query kinds ["operator_input", "host_reading", "capped_run"] '
                            'and cite their ids.',
        'workspace_files': 'Write working files under resources.verifier_inputs.work_dir. '
                           'Linked production packs and manifests are read-only.',
        'halt_policy': {'failed_checks_in_a_row': 2, 'failed_runs_in_a_row': 2, 'step': True},
        'approved_model_packs': {
            'build_base_engine': first_shard('muse-nvfp4-v4'),
            'requant_2bit': first_shard('muse-2bit-v4'),
            'size_prefill_batch': first_shard('muse-2bit-v4'),
        },
    },
    'allowed_effects': ['process.exec', 'workspace.read', 'workspace.write'],
    'target': 'spark-gb10',
    'budget': {'max_turns': 260, 'wall_clock_s': 216000},
    'initial_run_config': {'env': {}},
    'component_cc': 'weights.build_muse_nvfp4_reader',
    'source': {'subpath': 'llama.cpp-muse', 'pre_integration_commit': LLAMA_BASE, 'branch': 'muse-2bit-ttft'},
    'operator_labels': {'run': REPLAY},
    'resources': {
        'source': {'checkout': 'agent-workspace/llama.cpp-muse', 'base_commit': LLAMA_BASE,
                   'upstream': 'https://github.com/ggml-org/llama.cpp'},
        'capsules': ['weights.build_muse_nvfp4_reader', 'weights.build_expert_scale_wiring',
                     'weights.build_weight_pack_compiler', 'engine.size_prefill_batch', 'factory.engine_inspector',
                     'factory.source_workbench', 'factory.capped_runner', 'factory.lab_manager', 'factory.builder'],
        'checkpoint_dir': f'{MODELS}/NVFP4-st',
        'converter_python': '${FACTORY_MUSE_SPIKES}/spike-muse-tiny/.venv/bin/python',
        'pack_stem': PACK_STEM,
        'read_roots': [f'{MODELS}/NVFP4-st', f'{MODELS}/imatrix', f'{DEMO}/acc/data', '${FACTORY_REPO}/ops/spark/prompts',
                       '${FACTORY_MUSE_CAPS}/tiny', f'{DEMO}/pins', f'{DEMO}/graph-v4/packs'],
        'build_jobs': 8,
        'memory_cap': '96G',
        'need_available_gib': 100,
        'gate_wait_s': 28800,
        'verifier_inputs': {
            'note': 'Inputs of the capsule checker tools; tiny packs and checkpoints are small test fixtures, not the model.',
            'reader_python': '${FACTORY_MUSE_SPIKES}/spike-muse-tiny/.venv/bin/python',
            'reader_tiny_checkpoint': '${FACTORY_MUSE_CAPS}/tiny/ckpt/nvfp4',
            'wiring_tiny_dir': '${FACTORY_MUSE_CAPS}/tiny',
            'wiring_work_dir': '${FACTORY_HOME}/work/wiring',
            'checkpoint_index': f'{MODELS}/NVFP4-st/model.safetensors.index.json',
            'imatrix': f'{MODELS}/imatrix/imatrix-ggml-org.gguf',
            'disk_grant_bytes': 400000000000,
            'mmlu_test': f'{DEMO}/acc/data/data/test',
            'prompts_dir': '${FACTORY_REPO}/ops/spark/prompts/muse',
            'work_dir': '${FACTORY_HOME}/agent-workspace/work',
            'packs_dir': '${FACTORY_HOME}/packs',
        },
        'operator_inputs': {
            'checkpoint_digests': operator_input(
                f'{DEMO}/pins/pins.json',
                'operator: sha256 of every checkpoint shard from the Hugging Face download metadata (LFS etag, '
                'checked by the hub client at download, 2026-11-24), direct sha256 of the index, config, tokenizer '
                'and imatrix; no shard re-read. An input, not a product of this run.'),
            'earlier_lab_report': operator_input(
                f'{DEMO}/lab/report-abcde.json',
                'measurements of the Nov 25 overnight lab (hand-built engines, Q2_K pack), arms A to E, warm '
                "medians: context for planning, not evidence for this run's outputs.",
                'vs A (NVFP4 on E0): Q2_K (B) halves time to first token and lifts decode from 0.33 to 0.86 tok/s; '
                'the seeded cache (C) adds only on cold p512; the prefill batch (D) cuts p2048 TTFT from 607 s to '
                '114 s. Arm E (D plus the decode expert fill, engine.build_expert_fill) is NEGATIVE: decode 0.25 '
                'tok/s against about 0.80 on B, C and D, because the fill re-reads experts the GPU cache already '
                'serves (5.55 TB read).'),
            'earlier_accuracy_timing': operator_input(
                f'{DEMO}/acc/run.log',
                'progress log of the Nov 25 paired MMLU run (hand-built E0, Q2_K pack against NVFP4, -np 32 -kvu '
                '-b 4096 -ub 4096, 32 questions per request): per-arm load and scoring seconds. Planning context '
                'for checkpoint timing, not evidence for this run.',
                '2-bit-class arm (Q2_K): load about 185 s, about 6.3 s per question (147 to 282 s per 32); NVFP4 '
                'arm: load 312 to 357 s, about 10.8 s per question (321 to 485 s per 32). Reaching the 250 '
                'checkpoint on both arms took about 80 min of scoring plus loads; 430 about 2.3 h.'),
            'historical_default_log': operator_input(
                f'{DEMO}/graph-v4/runs/fd07412594dd4491864b5fddfbf37b2f/server.log',
                'Read-only historical E0 mixed-pack default-batch log for scheduler rehearsal; collect fresh rows '
                'for acceptance.',
                'Original device model buffer 37396.62 MiB, KV 716 MiB, compute and host 1609.04 MiB at ubatch 512.'),
            'convert_receipt': operator_input(
                f'{DEMO}/replay-r8/convert.json', 'Historical host production receipt for read-only conversion replay.'),
            'quantize_receipt': operator_input(
                f'{DEMO}/replay-r8/quantize.json',
                'Historical host production receipt for read-only quantization replay.'),
            'historical_prefill_B': operator_input(f'{DEMO}/lab/B.stderr.log', HISTORICAL_PREFILL),
            'historical_prefill_Bub': operator_input(f'{DEMO}/lab/Bub.stderr.log', HISTORICAL_PREFILL),
        },
        'device_budget_mib': 110000,
    },
}
TASK_ORDER = ('task_id', 'objective', 'constraints', 'allowed_effects', 'target', 'budget', 'contract_id',
              'initial_run_config', 'component_cc', 'source', 'operator_labels', 'resources', 'plan')


def dump(document):
    return json.dumps(document, indent=1) + '\n'


def checked_contract(root, contract):
    """The authored contract, after the checks that tie it to this example."""
    if (contract['contract_id'], contract['version']) != (TASK_ID, REVISION):
        raise ValueError(f'{REVISION_KEY}: unexpected Muse contract identity or revision')
    document = contract['extensions']['factory.node-contracts']
    if document['format'] != 'factory.node-contracts/2':
        raise ValueError('Muse generator requires an authored v2 contract; convert with scripts/factory/convert_node_contracts.py')
    nodes = document['nodes']
    if tuple(n['node_id'] for n in nodes) != NODES:
        raise ValueError(f'{REVISION_KEY}: expected exactly the eight planned nodes')
    selected = set(TASK['resources']['capsules'])
    for node in nodes:
        entries = [row for cc in node['ccs'] for row in cc['checker']['tools']]
        if node['kind'] == 'build' and not entries:
            raise ValueError(f"{node['node_id']} has no capsule checking its build outputs")
        if len({entry['cc'] for entry in node['ccs']}) != len(node['ccs']):
            raise ValueError(f"{node['node_id']}: duplicate bound CC")
        for entry in node['ccs']:
            if entry['cc'] not in selected:
                raise ValueError(f"{node['node_id']}: CC {entry['cc']} is outside the task selection")
            for row in entry['checker']['tools']:
                if row['tool'].rpartition('.')[0] != entry['cc']:
                    raise ValueError(f"{node['node_id']}: checker tool {row['tool']} belongs to another CC")
    text = dump(contract)
    for job in (CONVERT, QUANTIZE):
        if job['job_id'] not in text or job['producer'] not in text:
            raise ValueError(f'{REVISION_KEY}: replay provenance for job {job["job_id"]} is missing')
    for name, pin in contract['inputs'].items():
        if 'repo_path' in pin:
            data = (root / pin['repo_path']).read_bytes()
            if len(data) != pin['size'] or hashlib.sha256(data).hexdigest() != pin['sha256']:
                raise ValueError(f'input {name} does not match its pin ({pin["repo_path"]})')
    return contract


def plan_of(contract):
    nodes = contract['extensions']['factory.node-contracts']['nodes']
    return dict(format='factory.plan/1', planner='Muse demo revision 8', nodes=[
        dict(node_id=n['node_id'], node_contract=n['node_id'], depends_on=n.get('predecessors', []),
             title=n['objective']) for n in nodes])


def task_of(contract):
    task = dict(json.loads(json.dumps(TASK)), task_id=TASK_ID, objective=contract['purpose'],
                contract_id=TASK_ID, plan=f'{TASK_ID}.plan.json')
    task['constraints'].update(contract_revision=REVISION_KEY,
                               contract_sha256=hashlib.sha256(dump(contract).encode()).hexdigest())
    return {key: task[key] for key in TASK_ORDER}


def outputs(root):
    """{path: text} of the three example files, from the authored contract and the definitions above."""
    root = Path(root)
    factory = root / 'jiuwenswarm/factory'
    contract_path = factory / 'contracts' / f'{REVISION_KEY}.json'
    contract = checked_contract(root, json.loads(contract_path.read_text(encoding='utf-8')))
    return {contract_path: dump(contract),
            factory / 'tasks' / f'{TASK_ID}.json': dump(task_of(contract)),
            factory / 'tasks' / f'{TASK_ID}.plan.json': dump(plan_of(contract))}


def main(argv):
    check = '--check' in argv
    args = [a for a in argv if a != '--check']
    root = Path(args[0]) if args else Path(__file__).resolve().parents[2]
    stale = []
    files = outputs(root)
    task_path = root / 'jiuwenswarm/factory/tasks' / f'{TASK_ID}.json'
    if not check and task_path.exists():
        pin = json.loads(task_path.read_bytes())['constraints']
        if pin.get('contract_revision') == REVISION_KEY:
            path = root / 'jiuwenswarm/factory/contracts' / f'{REVISION_KEY}.json'
            if hashlib.sha256(files[path].encode()).hexdigest() != pin['contract_sha256']:
                raise ValueError(f'{REVISION_KEY} is pinned. Publish changed contract bytes under a new revision.')
    for path, text in files.items():
        current = path.read_bytes() if path.exists() else None
        if current != text.encode('utf-8'):
            stale.append(path)
            if not check:
                path.write_bytes(text.encode('utf-8'))
    for path in stale:
        print(('stale: ' if check else 'wrote: ') + str(path.relative_to(root)))
    return 1 if check and stale else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
