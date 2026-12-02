#!/usr/bin/env python3
"""Exercise recipe repair using the actual compiler capsule checker and a scripted node verifier.

The scheduler admits a final, the actor submits a synthetic q1_0 recipe, and the capsule tool rejects it.
The actor fixes the recipe under the same final. The node verifier then requests explicit census evidence.
A scheduler revision adds that criterion and the rerun closes under the new final.

The actor and both reviewers are scripted. Use --live to run the JiuwenSwarm scheduler for finalization and revision.

Usage (from the repo root): python scripts/factory/drill_repair.py [--live] [--keep]
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
if (REPO / 'jiuwenswarm').is_dir() and str(REPO) not in sys.path:  # a checkout; else the installed package (an image)
    sys.path.insert(0, str(REPO))
import jiuwenswarm  # noqa: E402

PACKAGE = Path(jiuwenswarm.__file__).resolve().parent
CAPSULE = PACKAGE / 'factory/ccs/weight_pack_compiler'
BASE = PACKAGE / 'factory/contracts/muse-2bit-demo-r8.json'  # Muse arms, metrics, requirement ids
CC = 'weights.build_weight_pack_compiler'
TARGET = 'iq2_xxs,down=q2_k'


def node_contracts(disk_grant):
    """plan_recipe (preliminary, as requant_2bit's recipe output) -> build -> deliver."""
    plan = dict(
        node_id='plan_recipe', kind='build', stage='preliminary',
        objective='Plan the mixed 2-bit recipe for the source pack: routed gate and up experts IQ2_XXS, down Q2_K, '
                  'every other tensor at its source type.',
        requirement_ids=['B', 'pack_2bit_census'],
        inputs=[{'name': 'source', 'from': 'task:source'}],
        outputs=[dict(name='recipe', kind='evidence', criteria=[
            'Names the source pack digest, the target type per tensor role and the imatrix; every chosen type is '
            'in the admitted GB10 list.'])],
        evidence_obligations=['mandatory_checks'],
        node_limits=dict(turns=20, build_attempts=3),
        authority_ceiling=dict(effects=['workspace.read', 'workspace.write', 'process.exec'], workspace='write'),
        work=dict(helpful_ccs=[CC], eligible_ccs=[CC, 'factory.node_check'],
                  capability=f'{CC}.plan_recipe'),
        ccs=[dict(cc=CC, outputs=['recipe'], checker=dict(tools=[
            dict(tool=f'{CC}.verify_recipe', outputs=['recipe'], stage='native CC execution', inputs=dict(target=TARGET, disk_grant_bytes=disk_grant))]))],
        verifier=dict(review=True),
        slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs',
                'from': 'The capsule catalog and what failed before for this node.'},
               {'id': 'concrete', 'at': 'outputs.recipe.criteria', 'kind': 'criteria',
                'from': 'The source pack census: one criterion naming the expected tensor counts per type.'}],
        briefing=dict(summary='Plan only; no conversion runs in this node.',
                      facts=[f'The contract pins the target {TARGET}.']),
        hands_to='build')
    build = dict(node_id='build', kind='build', objective='Convert with the accepted recipe.',
                 predecessors=['plan_recipe'], inputs=[{'name': 'recipe', 'from': 'plan_recipe.recipe'}],
                 outputs=[dict(name='sources', kind='source_bundle')], node_limits=dict(build_attempts=1),
                 ccs=[dict(cc='factory.evidence', outputs=['sources'], checker=dict(tools=[]))], verifier=dict(review=False), hands_to='deliver')
    deliver = dict(node_id='deliver', kind='deliver', objective='Send the build to the lab manager.',
                   requirement_ids=['B'], predecessors=['build'], inputs=[{'name': 'sources', 'from': 'build.sources'}],
                   outputs=[dict(name='lab_request', kind='lab_request')], ccs=[dict(cc='factory.evidence', outputs=['lab_request'], checker=dict(tools=[]))], verifier=dict(review=False),
                   hands_to='lab_manager')
    return dict(format='factory.node-contracts/2', nodes=[plan, build, deliver])


class Reviewer:
    """A scripted checker and node verifier (no model)."""
    identity = 'drill-reviewer'

    def __init__(self):
        self.has_census = False

    def __call__(self, prompt, *, role, workspace):
        if role == 'checker':
            reply = dict(verdict='pass', rules=[dict(rule='verified_recipe', status='pass',
                                                    evidence='compiler recipe tool rows')], findings=[])
        else:
            reply = dict(verdict='pass' if self.has_census else 'fail',
                         outputs=[dict(output='recipe', status='pass', evidence='compiler recipe')],
                         issues=[] if self.has_census else [
                             dict(severity='blocker', output='recipe', what='Cite the expected tensor census',
                                  evidence='recipe result', likely_cause='work')])
        return json.dumps(reply)


def capability(name, **inputs):
    proc = subprocess.run([sys.executable, str(CAPSULE / 'run.py')], capture_output=True, text=True,
                          input=json.dumps({'capability': name, 'inputs': inputs}))
    response = json.loads(proc.stdout)
    assert response['outcome'] == 'ok', response
    return response['outputs']


def fake_final(prelim):
    from jiuwenswarm.factory.node_finalize import draft_final
    final = draft_final(prelim)
    final['outputs'][0]['criteria'].append('Every routed gate/up expert is iq2_xxs and every down expert q2_k.')
    return final


def run_drill(scratch, *, live=False):
    """Exercise the verifier and repair turn in a fresh scratch directory; return the observed outcome."""
    from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture as fx
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.taskgraph import plan_get, plan_patch, seed_plan

    def update(store, task, **change):
        return plan_patch(store, task, {'update': [change]}, plan_get(store, task)['rev'], 1)

    def show(title, value):
        print(f'\n--- {title}\n' + json.dumps(value, indent=1, ensure_ascii=False, default=str)[:4000])

    home = scratch / 'factory'
    if live:
        from jiuwenswarm.factory.scheduler_agent import unavailable
        problems = unavailable(home, 'drill')
        if problems:
            raise RuntimeError('; '.join(problems))

    with patch.dict(os.environ, FACTORY_HOME=str(home), JOBQ_DIR=str(scratch / 'jobq')), Store(home) as store:
        (scratch / 'pack').mkdir()
        src = fx.make_source(scratch / 'pack')
        imatrix = scratch / 'imatrix.gguf'
        imatrix.write_bytes(b'synthetic importance matrix')
        document = json.loads(BASE.read_text(encoding='utf-8'))
        disk_grant = shutil.disk_usage(scratch).free
        nodes = node_contracts(disk_grant)
        document['extensions']['factory.node-contracts'] = nodes
        contract = scratch / 'contract.json'
        contract.write_text(json.dumps(document), encoding='utf-8')
        task = 'drill'
        store.create_task(dict(task_id=task, objective='repair drill', contract_id=str(contract),
                               constraints={'scheduler': {'max_node_attempts': 3}},
                               budget={'max_turns': 20, 'wall_clock_s': 3600}))
        seed_plan(store, store.get_task(task))
        store.advance_decision(task, 0, {'hypothesis': 'plan the recipe'})
        # The source pack and its header census: in the Muse graph these come from ingest_nvfp4 upstream; here the
        # operator imports them, so the scheduler can fill the census slot from facts instead of guessing.
        census_recipe = scratch / 'census.json'
        capability('plan_recipe', pack_manifest=str(src[0]), hash=True, recipe_out=str(census_recipe), target='q2_k')
        from collections import Counter
        counts = Counter((t['role'], t['source_type']) for t in json.loads(census_recipe.read_text())['tensors'])
        census = '; '.join(f'{role} {kind}: {n}' for (role, kind), n in sorted(counts.items()))
        import hashlib
        store.append_observation(task, dict(kind='operator_input', host_run=dict(by='operator'), values=dict(
            key='source_pack', path=str(src[0]), sha256=hashlib.sha256(Path(src[0]).read_bytes()).hexdigest(),
            bytes=Path(src[0]).stat().st_size, how='tiny synthetic NVFP4 source pack (first shard of 2), read from '
            'its GGUF headers', results='tensor census by role and source type: ' + census)))
        print(f'operator input source_pack: {census}')
        prelim = nodes['nodes'][0]
        show('preliminary contract (planner)', {k: prelim[k] for k in ('work', 'ccs', 'verifier', 'outputs', 'slots')})

        def fake_scheduler(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None, **_):
            with Store(home) as own:
                if mode == 'finalize':
                    result = scheduler.finalize(own, task_id, node_id, fake_final(prelim), 'bind the compiler', turn=turn)
                elif mode == 'revise':
                    current = scheduler.recorded_finals(own, task_id)[-1]['final']
                    revised = json.loads(json.dumps(current))
                    revised['outputs'][0]['criteria'].append('Cite the expected tensor census by role and source type.')
                    result = scheduler_actions.revise_final(own, task_id, node_id, revised, 'pin the target in the brief', dict(
                        what_failed='the recipe result did not cite the expected tensor census',
                        what_to_change='cite the expected tensor census and keep the pinned iq2_xxs,down=q2_k target', evidence_ids=[check_id]), turn=turn)
                else:
                    raise ValueError(f'Unexpected scheduler mode {mode}')
                if not result['admitted']:
                    raise RuntimeError(f'{mode} refused: {result["problems"]}')
            return 0

        # 1. finalize
        controller = Controller(store=store, facade=object(), scheduler=None if live else fake_scheduler)
        state = controller._load(task)
        state['started'] = state['tick'] = controller.clock()
        state['active_s'] = 0
        held = controller._finalize_pending(task, state)
        finals = scheduler.recorded_finals(store, task)
        print(f'\n[1] finalize: held={held} turns={[o["outcome"] for o in scheduler.turn_outcomes(store, task)]}')
        assert finals, 'no final admitted'
        final = finals[-1]
        show('final contract (scheduler)', dict(diff=final['diff'], rationale=final.get('rationale'),
                                                 bound=final['final']['ccs'], verifier=final['final']['verifier']))
        assert final['final']['ccs'][0]['checker']['tools'][0]['inputs']['target'] == TARGET, 'target changed'

        reviewer = Reviewer()
        checks = NodeChecks(store, reviewer=reviewer)
        update(store, task, node_id='plan_recipe', state='running')

        def attempt(target, label, *, cite_census=False):
            recipe = scratch / f'recipe-{label}.json'
            planned = capability('plan_recipe', pack_manifest=str(src[0]), imatrix=str(imatrix), hash=True,
                                 recipe_out=str(recipe), target=target, disk_grant_bytes=disk_grant,
                                 llama_quantize='/opt/llama.cpp/bin/llama-quantize')
            record = store.append_observation(task, dict(kind='measurement', values=dict(
                node_id='plan_recipe', output='recipe', recipe=str(recipe), pack_manifest=str(src[0]), target=target,
                planned=planned['done'], **({'source_census': census} if cite_census else {}))))
            candidate = dict(refs={'evidence_ids': [record['obs_id']]})
            signoff = checks.start(task, 'plan_recipe', output='cc:' + CC,
                                   candidates={'recipe': dict(candidate, verifier_inputs=dict(
                                       recipe=str(recipe), pack_manifest=str(src[0])))},
                                   step_claim=f'Planned {target}', background=False)
            if not signoff['passed']:
                return signoff, None
            reviewer.has_census = cite_census
            verdict = checks.start(task, 'plan_recipe', output='node', candidates={'recipe': candidate},
                                   background=False)
            return signoff, verdict

        bad, skipped = attempt('q1_0', 'q1')
        show('failed capsule checker', bad['findings'])
        assert bad['outcome'] == 'fail' and bad['findings'] and skipped is None, bad['reason']
        assert not scheduler_actions.revisions(store, task, 'plan_recipe')
        corrected, failed = attempt(TARGET, 'fixed')
        assert corrected['passed'] and corrected['generation']['final'] == final['digest'], corrected['reason']
        assert failed['outcome'] == 'fail' and failed['issues'], failed
        update(store, task, node_id='plan_recipe', state='failed', reason='node verdict requested census evidence')

        # 3. scheduler repair
        had = controller._revise_failed(task, state)
        revs = scheduler_actions.revisions(store, task, 'plan_recipe')
        print(f'\n[3] revise: nodes={had} turns={[o["outcome"] for o in scheduler.turn_outcomes(store, task)]}')
        assert revs, 'the scheduler did not revise'
        item = next(i for i in scheduler.next_work(store, task)['runnable'] if i['node_id'] == 'plan_recipe')
        show('revision and worker brief', dict(revision=revs[-1]['revision'], reason=revs[-1]['reason'],
                                               diff=revs[-1].get('diff'), brief=item.get('worker_brief')))
        brief = json.dumps(item.get('worker_brief') or {})
        assert 'iq2_xxs' in brief, 'the brief does not name the pinned target'

        # 4. the worker follows the brief
        update(store, task, node_id='plan_recipe', state='running')
        signed, good = attempt(TARGET, 'iq2', cite_census=True)
        print(f'\n[4] worker planned {TARGET} -> check {good["obs_id"]} passed={good["passed"]} '
              f'under final {good.get("generation", {}).get("final", "")[:12]}')
        assert good['passed'] and good['generation']['final'] == item['final_contract']
        update(store, task, node_id='plan_recipe', state='done', evidence_ids=[signed['obs_id'], good['obs_id']])
        print('\nDRILL PASSED')
        return dict(failed_check=bad['obs_id'], passed_check=good['obs_id'], revision=revs[-1]['revision'])


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--live', action='store_true', help='run the JiuwenSwarm scheduler agent for steps 1 and 3')
    parser.add_argument('--keep', action='store_true')
    args = parser.parse_args(argv)
    scratch = Path(tempfile.mkdtemp(prefix='factory-drill-'))
    try:
        run_drill(scratch, live=args.live)
    except (AssertionError, RuntimeError) as error:
        print(f'\nDRILL FAILED: {error}')
        return 1
    finally:
        if args.keep:
            print(f'scratch kept: {scratch}')
        else:
            shutil.rmtree(scratch)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
