"""Native CC packet entry point for task-scoped evidence capabilities."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from .store import FactoryError, NotFound, ScopeDenied, Store


def fields(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or set(required) - set(value):
        raise ValueError('Invalid or missing input fields')


def artifact_source(record, packet):
    if ('path' in record) == ('text' in record):
        raise ValueError('Supply exactly one of path or text')
    if 'text' in record:
        if not isinstance(record['text'], str):
            raise ValueError('text must be a string')
        return record['text'].encode('utf-8')
    if not isinstance(record['path'], str) or not record['path']:
        raise ValueError('path must be a nonempty string')
    roots = [Path(value).expanduser().resolve() for value in
             (packet.get('output_dir'), os.environ.get('FACTORY_WORKSPACE')) if isinstance(value, str) and value]
    candidate = Path(record['path']).expanduser()
    if not candidate.is_absolute():
        if not roots:
            raise ScopeDenied('Artifact publication requires an authorized directory')
        candidate = roots[0] / candidate
    candidate = candidate.resolve()
    if not any(candidate.is_relative_to(root) for root in roots):
        raise ScopeDenied('Artifact path is outside output_dir and workspace')
    if not candidate.is_file():
        raise ValueError('Artifact path must name an existing file')
    return candidate


from .controller import ENGINE_CONTRACTS  # noqa: E402


def dispatch(store, task_id, capability, packet):
    from .components import SELECTED_BINDING
    from jiuwenswarm.ccv2.ccv2 import Host
    task = store.get_task(task_id)
    binding = task.get('constraints', {}).get('execution_binding')
    base = getattr(store,'_store',store)
    token = SELECTED_BINDING.set((Host(base.home/'ccstore',session_grants=[]),binding) if binding else None)
    try:
        return _dispatch(store,task_id,capability,packet)
    finally:
        SELECTED_BINDING.reset(token)


def _dispatch(store, task_id, capability, packet):
    from .execution_binding import verify_task
    verify_task(store, task_id)
    inputs = packet.get('inputs', {})
    # Jobs that name a node: precondition, authority ceiling and node limits, held under a node lock.
    from .scheduler import admitted
    from .parallel import refuse_cross_node
    refuse_cross_node(capability, inputs, inputs.get('record') if isinstance(inputs, dict) else None)
    with admitted(store, task_id, capability, inputs):
        return _route(store, task_id, capability, packet, inputs)


def _route(store, task_id, capability, packet, inputs):
    node_link = {'node_id': inputs['node_id']} if 'node_id' in inputs else {}
    for prefix, module in (('evidence_digest.', 'evidence_digest'),
                           ('source_workbench.', 'source_workbench'),
                           ('capped_runner.', 'capped_run'),
                           ('branch_workbench.', 'branch_workbench'),
                           ('lab_evidence.', 'lab_evidence'),
                           ('throughput_workbench.', 'throughput_workbench'),
                           ('prefill_workbench.', 'prefill_workbench'),
                           ('cc_qualification.', 'cc_qualification'),
                           ('job_packages.', 'job_packages'),
                           ('lab_manager.', 'lab_manager'),
                           ('node_check.', 'node_check'),
                           ('inference_methods.', 'experiment_methods')):
        if capability.startswith(prefix):
            from importlib import import_module
            return import_module('.' + module, __package__).dispatch(
                store, task_id, capability.removeprefix(prefix), inputs)
    if capability.startswith('hypotheses.'):
        from .hypotheses import dispatch as hypothesis_dispatch
        return hypothesis_dispatch(store, task_id, capability.removeprefix('hypotheses.'), inputs)
    if capability.startswith('factory_loop.'):
        from .loop import dispatch as loop_dispatch
        return loop_dispatch(store, task_id, capability.removeprefix('factory_loop.'), inputs)
    if capability.startswith('expert_prediction.'):
        from .expert_prediction import dispatch as prediction_dispatch
        return prediction_dispatch(store, task_id, capability.removeprefix('expert_prediction.'), inputs)
    if capability.startswith('deep_profile.'):
        from .deep_profile import dispatch as profile_dispatch
        return profile_dispatch(store, task_id, capability.removeprefix('deep_profile.'), inputs)
    if capability.startswith('benchmark.'):
        from .benchmark import Benchmark
        if hasattr(store, '_check'):
            store._check(task_id, write=True)
            host = store._store
        else:
            host = store
        manager = Benchmark(host)
        operation = capability.removeprefix('benchmark.')
        if operation == 'submit':
            fields(inputs, {'contract_id', 'idem_key'}, {'contract_id', 'idem_key'})
            result = manager.submit(task_id, **inputs)
            return {'result': {k: result[k] for k in ('attempt_id', 'state', 'jobq_id')}}
        fields(inputs, {'attempt_id'}, {'attempt_id'})
        if operation not in {'status', 'result'}:
            raise ValueError('Unknown benchmark capability')
        return {'result': getattr(manager, operation)(task_id, **inputs)}
    if capability == 'strata_prefill.apply':
        from .strata_prefill import dispatch as prefill_dispatch
        return prefill_dispatch(inputs)
    if capability == 'strata_components.apply':
        from .strata_components import dispatch as component_dispatch
        return component_dispatch(inputs)
    if capability.startswith('methodology.'):
        from .methodology import dispatch as methodology_dispatch
        return methodology_dispatch(store, task_id, capability.removeprefix('methodology.'), inputs)
    if capability.startswith('expert_streaming.'):
        from .expert_streaming import dispatch as streaming_dispatch
        return streaming_dispatch(store, task_id, capability.removeprefix('expert_streaming.'), inputs)
    if capability in {'scheduler.revise', 'scheduler.cc_request', 'scheduler.replan', 'scheduler.reopen'}:
        # After a failed check (a revise turn): control code checks each action (scheduler_actions.py).
        if os.environ.get('FACTORY_AGENT_ROLE') != 'scheduler':
            raise ScopeDenied('Only the scheduler agent revises finals, requests capsules or asks for a replan')
        turn = os.environ.get('FACTORY_SCHEDULER_TURN', '').strip()
        if not turn:
            raise ScopeDenied('A scheduler action needs the host-issued turn token (FACTORY_SCHEDULER_TURN)')
        from . import scheduler_actions as actions
        if capability == 'scheduler.revise':
            fields(inputs, {'node_id', 'final', 'rationale', 'worker_brief'}, {'node_id', 'final', 'rationale'})
            return {'result': actions.revise_final(store, task_id, inputs['node_id'], inputs['final'], inputs['rationale'],
                                                   inputs.get('worker_brief'), turn=turn)}
        if capability == 'scheduler.reopen':  # a join's merge conflict: reopen one predecessor with a brief
            fields(inputs, {'node_id', 'predecessor', 'rationale', 'worker_brief'},
                   {'node_id', 'predecessor', 'rationale', 'worker_brief'})
            return {'result': actions.reopen_for_merge(store, task_id, inputs['node_id'], inputs['predecessor'],
                                                       inputs['rationale'], inputs['worker_brief'], turn=turn)}
        if capability == 'scheduler.cc_request':
            fields(inputs, {'node_id', 'kind', 'target', 'capability', 'evidence_ids', 'why'},
                   {'node_id', 'kind', 'evidence_ids', 'why'})
            request = {k: v for k, v in inputs.items() if k != 'node_id'}
            return {'result': actions.request_cc(store, task_id, inputs['node_id'], request, turn=turn)}
        fields(inputs, {'node_id', 'reason', 'evidence_ids'}, {'node_id', 'reason', 'evidence_ids'})
        return {'result': actions.request_replan(store, task_id, inputs['node_id'], inputs['reason'],
                                                 inputs['evidence_ids'], turn=turn)}
    if capability in {'scheduler.brief', 'scheduler.propose', 'scheduler.capsule', 'scheduler.evidence'}:
        from .scheduler import finalize, finalize_brief
        from .scheduler_brief import capsule_read, evidence_read
        if capability == 'scheduler.capsule':  # read-only: a catalog capsule's files, or one of them
            fields(inputs, {'id', 'path', 'offset'}, {'id'})
            if hasattr(store, '_check'):
                store._check(task_id)
            return {'capsule': capsule_read(inputs['id'], inputs.get('path'), inputs.get('offset', 0))}
        if capability == 'scheduler.evidence':  # read-only: one record of this task in full
            fields(inputs, {'id', 'offset'}, {'id'})
            return {'record': evidence_read(store, task_id, inputs['id'], inputs.get('offset', 0))}
        if capability == 'scheduler.brief':
            fields(inputs, {'node_id'}, {'node_id'})
            return {'brief': finalize_brief(store, task_id, inputs['node_id'],
                                            model_packet=os.environ.get('FACTORY_AGENT_ROLE') == 'scheduler')}
        if os.environ.get('FACTORY_AGENT_ROLE') != 'scheduler':
            raise ScopeDenied('Only the scheduler agent proposes final node contracts')
        fields(inputs, {'node_id', 'final', 'rationale'}, {'node_id', 'final', 'rationale'})
        proposal = inputs['final']
        if isinstance(proposal, dict):
            try:
                from .scheduler import _contracts, preliminary_for
                from .taskgraph import plan_get
                _host = getattr(store, '_store', store)
                _task = _host.get_task(task_id)
                _node = next((n for n in plan_get(_host, task_id)['nodes'] if n['node_id'] == inputs['node_id']), None)
                _prelim = preliminary_for(_task, _node, _contracts(_host, _task)) if _node else None
                if isinstance(_prelim, dict):
                    proposal = dict(proposal)
                    _obj = proposal.get('objective')
                    if _prelim.get('objective') and (not isinstance(_obj, str) or not _obj.strip() or len(_obj) > 300):
                        proposal['objective'] = _prelim['objective']
                    proposal.setdefault('stage', 'final')
            except Exception:
                pass
        if os.environ.get('FACTORY_SCHEDULER_PREVIEW') == '1':
            from .scheduler import preview_proposal
            return {'result': preview_proposal(store, task_id, inputs['node_id'], proposal, inputs['rationale'])}
        # The controller issues one token per scheduler turn (scheduler.issue_turn); admission rechecks it, so a
        # proposal is bound to its task, node, brief revision and deadline. No token, no proposal.
        turn = os.environ.get('FACTORY_SCHEDULER_TURN', '').strip()
        if not turn:
            raise ScopeDenied('A scheduler proposal needs the host-issued turn token (FACTORY_SCHEDULER_TURN)')
        return {'result': finalize(store, task_id, inputs['node_id'], proposal, inputs['rationale'],
                                   by='scheduler-agent', turn=turn)}
    if capability == 'evidence.plan_next':
        fields(inputs, set())
        from .scheduler import next_work
        if hasattr(store, '_check'):
            store._check(task_id)
        return {'next': next_work(getattr(store, '_store', store), task_id)}
    if capability in {'evidence.plan_get', 'evidence.plan_patch'}:
        from .taskgraph import plan_get
        if capability == 'evidence.plan_get':
            fields(inputs, {'rev'})
            return {'plan': plan_get(store, task_id, **inputs)}
        fields(inputs, {'patch', 'expected_graph_rev', 'decision_rev'},
               {'patch', 'expected_graph_rev', 'decision_rev'})
        from .parallel import publish_patch
        return {'plan': publish_patch(store, task_id, **inputs)}
    if capability.startswith('lifecycle.'):
        fields(inputs, {'attempt_id'}, {'attempt_id'})
        operation = capability.removeprefix('lifecycle.')
        if operation not in {'status', 'recover'}:
            raise ValueError('Unknown lifecycle capability')
        from .manager import Manager
        if hasattr(store, '_check'):
            store._check(task_id, write=True)
            host = store._store
        else:
            host = store
        manager = Manager(host, host.home / 'lab-spool')
        attempt = manager.jobs._get(inputs['attempt_id'])
        if attempt['task_id'] != task_id or attempt['kind'] != 'lab' or attempt['request'].get('adapter') != 'strata-v1':
            raise ScopeDenied('Lifecycle requires a current-task Strata lab attempt')
        if operation == 'recover' and attempt['state'] not in {'succeeded','failed','cancelled'}:
            raise ValueError('Only terminal attempts may be recovered; cancel active work through lab_client')
        result = manager.result(attempt['attempt_id'])
        return {'analysis': result}
    if capability.startswith('lab.'):
        from .manager import Manager
        operation = capability.removeprefix('lab.')
        if operation not in {'submit', 'status', 'cancel', 'result', 'ab_submit', 'ab_status', 'ab_result', 'intake'}:
            raise ValueError('Unknown lab capability')
        if hasattr(store, '_check'):
            store._check(task_id, write=True)
            host = store._store
        else:
            host = store
        manager = Manager(host, host.home / 'lab-spool')
        if operation == 'intake':
            fields(inputs, {'contract_id'}, {'contract_id'})
            from .contract import load_for_task
            from .llama_adapter import intake, sha
            task=host.get_task(task_id);contract=load_for_task(task,inputs['contract_id'])
            if sha(contract.path)!=task.get('constraints',{}).get('contract_sha256'):raise ValueError('Pinned intake contract changed')
            return {'analysis':intake(contract)}
        if operation == 'ab_submit':
            required = {'base_image', 'candidate_image', 'base_env', 'candidate_env', 'rounds', 'idem_key', 'component'}
            fields(inputs, required | {'contract_id', 'node_id', 'resident_comparison'}, required)
            return manager.ab_submit(task_id, **inputs)
        if operation == 'submit':
            fields(inputs, {'image', 'build_attempt_id', 'contract_id', 'run_config', 'idem_key', 'node_id'},
                   {'image', 'build_attempt_id', 'contract_id', 'run_config', 'idem_key'})
            admission = manager.admit(task_id, inputs['image'], inputs['build_attempt_id'])
            attempt = manager.submit_run(task_id, admission['admission_id'], inputs['contract_id'],
                                         inputs['run_config'], inputs['idem_key'], **node_link)
            return dict(admission=admission, **{k: attempt[k] for k in ('attempt_id', 'state', 'jobq_id')})
        fields(inputs, {'attempt_id'}, {'attempt_id'})
        attempt = manager.jobs._get(inputs['attempt_id'])
        if attempt['task_id'] != task_id or attempt['kind'] != 'lab':
            raise ScopeDenied('Lab attempt belongs to another task or capability')
        if operation.startswith('ab_') and attempt['request'].get('mode') != 'ab':
            raise ValueError('A/B operation requires an A/B attempt')
        return getattr(manager, operation)(inputs['attempt_id'])
    if capability.startswith('builder.'):
        from .builder import Builder
        operation = capability.removeprefix('builder.')
        if operation not in {'submit', 'status', 'cancel', 'result', 'inspect_checkout'}:
            raise ValueError('Unknown builder capability')
        # Unwrap only after enforcing the current task's write boundary. Read
        # grants must never allow cancellation or use of another task's build.
        if hasattr(store, '_check'):
            store._check(task_id, write=True)
            host = store._store
        else:
            host = store
        builder = Builder(host)
        if operation == 'submit':
            fields(inputs, {'request', 'idem_key', 'node_id'}, {'request', 'idem_key'})
            attempt = builder.submit(task_id, inputs['request'], inputs['idem_key'], **node_link)
            return {key: attempt[key] for key in ('attempt_id', 'state', 'jobq_id')}
        fields(inputs, {'attempt_id'}, {'attempt_id'})
        attempt = builder.jobs._get(inputs['attempt_id'])
        if attempt['task_id'] != task_id or attempt['kind'] != 'build':
            raise ScopeDenied('Attempt belongs to another task or is not a build')
        return getattr(builder, operation)(inputs['attempt_id'])
    if capability == 'evidence.query':
        fields(inputs, {'kinds', 'text', 'since', 'limit', 'task_id'})
        options = dict(inputs)
        target = options.pop('task_id', task_id)
        return store.query(target, **options)
    if capability == 'evidence.read':
        fields(inputs, {'id', 'task_id'}, {'id'})
        if not isinstance(inputs['id'], str) or not inputs['id']:
            raise ValueError('id must be a nonempty string')
        if 'task_id' in inputs:
            return store.read(inputs['task_id'], inputs['id'])
        # The advertised interface needs only an evidence id. Prefer the
        # current task, then search explicitly granted tasks in stable order.
        for target in [task_id, *sorted(store.readable - {task_id})]:
            try:
                return store.read(target, inputs['id'])
            except NotFound:
                continue
        raise NotFound('Record not found')
    if capability != 'evidence.publish':
        raise ValueError('Unknown evidence capability')
    if not hasattr(store, '_check'):
        store = store.scoped(task_id)
    fields(inputs, {'type', 'record', 'expected_rev'}, {'type', 'record'})
    record = inputs['record']
    if not isinstance(record, dict):
        raise ValueError('record must be an object')
    record = dict(record)
    if record.get('task_id', task_id) != task_id:
        raise ScopeDenied('Publication belongs to another task')
    if inputs['type'] == 'observation':
        if 'expected_rev' in inputs:
            raise ValueError('expected_rev applies only to decisions')
        if record.get('kind') in {'ab_result', 'scoped_prefill_result'}:
            raise ScopeDenied('A/B acceptance is reserved for Manager evidence')
        if record.get('kind') in {'lab_request', 'lab_report', 'lab_answer'}:
            raise ScopeDenied('Lab request, report and answer evidence is reserved for the lab manager')
        return store.append_observation(task_id, record)
    if inputs['type'] == 'decision':
        if 'expected_rev' in record and 'expected_rev' in inputs and record['expected_rev'] != inputs['expected_rev']:
            raise ValueError('Conflicting expected_rev values')
        expected_rev = record.pop('expected_rev', inputs.get('expected_rev'))
        checkpoint = (store.get_task(task_id).get('constraints') or {}).get('dispatch_checkpoint')
        if checkpoint:
            from .dispatch_gate import validate_terminal
            validate_terminal(store, task_id, checkpoint, record)
        from .extensions import task_hooks
        task = store.get_task(task_id)
        for hook, config in task_hooks('decision', task):
            hook(getattr(store, '_store', store), task, config, record)
        if record.get('action', {}).get('type') == 'accept':
            from .acceptance import validate as validate_acceptance
            accepted = validate_acceptance(store, task_id)
            if store.get_task(task_id).get('constraints',{}).get('factory_loop',{}).get('comparison_templates'):
                if accepted['evidence_id'] not in record.get('evidence_ids',[]):
                    raise ValueError('Accept must cite the independently verified confirmation evidence')
        if store.get_task(task_id).get('contract_id') in ENGINE_CONTRACTS or record.get('action', {}).get('type') in {'keep_component', 'keep_dormant', 'revert_component'}:
            from .controller import validate_action
            sealed = bool(store.get_task(task_id).get('constraints',{}).get('factory_loop',{}).get('comparison_templates'))
            validate_action(record.get('action'), sealed_component=sealed and record['action']['type']=='keep_component')
            if record['action']['type'] == 'keep_component':
                from .controller import validate_keep_evidence
                validate_keep_evidence(store, task_id, record)
        from .parallel import publish_decision
        return publish_decision(store, task_id, expected_rev, record)
    if inputs['type'] == 'artifact':
        if 'expected_rev' in inputs:
            raise ValueError('expected_rev applies only to decisions')
        fields(record, {'task_id', 'artifact_id', 'path', 'text', 'media_type', 'producer_attempt'})
        source = artifact_source(record, packet)
        return store.put_artifact(task_id, record.get('artifact_id'), source,
                                  record.get('media_type', 'text/plain' if 'text' in record else 'application/octet-stream'),
                                  record.get('producer_attempt', packet.get('attempt')))
    raise ValueError('type must be observation, decision or artifact')


def input_reason(exc):
    """Keep actionable validation text while redacting configured credentials."""
    from .redact import sanitize
    message = sanitize(str(exc))
    return message[:12000 if 'Allowed knobs and ranges:' in message else 300]


def main():
    from . import telemetry
    started = time.perf_counter()
    packet, result, store = {}, None, None
    capability = sys.argv[1] if len(sys.argv) > 1 else ''
    task_id = os.environ.get('FACTORY_TASK_ID', '').strip()
    home = telemetry.home_path()
    telemetry.set_turn_env(home, task_id)
    try:
        if len(sys.argv) != 2:
            raise ValueError('One capability argument is required')
        packet = json.load(sys.stdin)
        if not isinstance(packet, dict):
            raise ValueError('Packet must be an object')
        if packet.get('capability', sys.argv[1]) != sys.argv[1]:
            raise ValueError('Packet capability differs from command')
        task_id = os.environ.get('FACTORY_TASK_ID', '').strip()
        if not task_id:
            raise ValueError('FACTORY_TASK_ID is required')
        readable = frozenset(t.strip() for t in os.environ.get('FACTORY_READ_TASKS', '').split(',') if t.strip())
        store = Store(home)
        if store:
            from .execution_binding import verify_task
            execution_binding_id = verify_task(store,task_id)
            if execution_binding_id is not None:
                telemetry.emit(home,'execution.binding',task_id,binding_id=execution_binding_id,capability=capability)
            # Inspector dispatch: returns a native envelope, including failed
            # probes with their observation/artifact references (F04).
            if sys.argv[1].startswith('inspector.'):
                from .inspector import dispatch as inspector_dispatch
                result = inspector_dispatch(store.scoped(task_id), task_id, sys.argv[1], packet)
            else:
                outputs = dispatch(store.scoped(task_id, readable), task_id, sys.argv[1], packet)
                result = {'outcome': 'ok', 'outputs': outputs}
    except FactoryError as exc:
        result = {'outcome': 'error', 'error': {'code': exc.code, 'message': str(exc)}}
    except (ValueError, TypeError, KeyError, OverflowError, sqlite3.ProgrammingError) as exc:
        result = {'outcome': 'error', 'error': {'code': 'INVALID_INPUT', 'message': input_reason(exc)}}
    except (OSError, sqlite3.Error):
        result = {'outcome': 'error', 'error': {'code': 'PERSISTENCE_FAILED', 'message': 'Evidence persistence failed'}}
    except Exception as exc:  # never leave the capsule without a typed, explainable envelope
        import traceback
        from .redact import sanitize
        traceback.print_exc()
        result = {'outcome': 'error', 'error': {'code': 'INTERNAL_ERROR',
                  'message': sanitize(f'{type(exc).__name__}: {exc}')[:400]}}
    finally:
        telemetry.call(home, task_id, capability, packet, result or {'outcome': 'error'}, started, store=store)
        if store is not None:
            store.close()
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
