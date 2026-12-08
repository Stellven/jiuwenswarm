"""Author a bounded experimental CC intake from one Scheduler-admitted RSI request."""
from . import cc_factory as factory
from . import cc_factory_program as program
from . import rsi_cc_requests
from .store import Store, encoded


INTAKE = 'cc_factory_generated_intake'
INSTRUCTION = (
    'Turn this capability request into a testable contract for the native fixture runtime. '
    'Use the consumer input field names and types established by the cited evidence. '
    'Select one of the allowed components. Define only the requested operation, using the '
    'verified operation ID when supplied. Return one JSON object with target (component ID), '
    'operation (operation ID), description, preserves, stock_fixture (argument and result schema), '
    'reference_program (one bounded expression), training and held_out. Each suite must contain '
    '2 to 16 cases, each with exactly id, operation, argument, expected. Case IDs and inputs must '
    'be distinct across both suites. Include a distinguishing boundary case. Use small, '
    'independently calculated expected outputs. The build agents will not receive held_out. '
    'If the evidence cannot support a bounded implementation, return {"unsupported":"reason"}.'
)


def enabled(store, task_id, request):
    if request.get('kind') != 'new' or not request.get('rsi_proposal_id'):
        return False
    task = store.get_task(task_id)
    config = task['constraints'].get('cc_factory') or {}
    return bool(config.get('component_map')) and 'process.exec' in task['allowed_effects']


def _target(output, proposal, components):
    if isinstance(output, dict) and set(output) == {'unsupported'}:
        raise ValueError(factory._text(output['unsupported']))
    factory._fields(output, 'target operation description preserves stock_fixture reference_program training held_out')
    component, operation = factory._name(output['target']), factory._name(output['operation'])
    if component not in components:
        raise ValueError('Generated intake target is outside the task component map')
    expected_operation = proposal.get('rsi_resolution_operation')
    if expected_operation and operation != expected_operation:
        raise ValueError('Generated operation differs from the verified RSI operation')
    target = dict(target=component, cc=proposal['cc'], version='1.0.0', scope='mapped',
                  symbol=proposal['cc'], changes=proposal['capability'], preserves=factory._text(output['preserves']),
                  stock_fixture=factory._text(output['stock_fixture']), primary_operation=operation,
                  operations={operation: factory._text(output['description'])},
                  reference_programs={operation: output['reference_program']},
                  training=output['training'], held_out=output['held_out'])
    factory._reproduce(target)
    return target


def run(store, task_id, request_id, *, runner=factory._jiuwen_turn):
    from .scheduler_actions import MODULE as scheduler_module

    if not isinstance(store, Store):
        raise TypeError('Proposal intake requires the trusted Factory store')
    record = store.read(task_id, request_id)
    request = factory._request(store, task_id, request_id)
    if (record.get('host_run') or {}).get('module') != scheduler_module or not enabled(store, task_id, request):
        raise ValueError('Proposal intake requires an admitted new RSI request')
    proposal = rsi_cc_requests.matching_proposal(store, task_id, request['node_id'], request)
    if not proposal or proposal['proposal_id'] != request['rsi_proposal_id'] or proposal['mode'] != 'new':
        raise ValueError('Generated intake must be bound to the admitted RSI proposal')
    components, seconds = factory._task_controls(store, task_id)
    finding = store.read(task_id, proposal['finding_id'])
    requirements = dict(cc=proposal['cc'], capability=proposal['capability'], why=proposal['why'],
                        operation=proposal.get('rsi_resolution_operation'), finding_id=proposal['finding_id'],
                        finding=finding['values'])
    source = dict(kind='rsi_proposal', proposal_id=proposal['proposal_id'], sha256=factory._digest(requirements),
                  finding_ref=proposal['rsi_finding_ref'])
    enrollment = dict(source=source, targets=components, previous_release=None, component_map=components,
                      intake_sha256=None, negative_control_pins={})

    def build(job, candidates):
        # The job claim precedes the model call; replay and concurrent polls share this attempt.
        source_text = encoded(requirements)
        if len(source_text.encode()) > factory.MAX_SOURCE:
            raise ValueError('Proposal evidence exceeds the bounded intake context')
        payload = dict(instruction=INSTRUCTION, requirements=requirements, components=components,
                       expression_interface=program.PROGRAM_SPEC)
        try:
            output, author_id = factory._author(store, task_id, job, proposal['cc'], 'intake_author', payload, runner)
            spec = _target(output, proposal, components)
        except TimeoutError:
            raise
        except (RuntimeError, TypeError, ImportError, KeyError, ArithmeticError) as exc:
            raise ValueError('Intake author failed: ' + type(exc).__name__) from exc
        intake = factory._save(store, task_id, INTAKE, dict(job_id=job['job_id'], request_id=request_id,
                      proposal_id=proposal['proposal_id'], author_id=author_id, source=source,
                      target=spec, intake_sha256=factory._digest(dict(source=source, targets=[spec]))))
        candidate = factory._build_candidate(store, task_id, job, spec, source, source_text, runner)
        candidates.append(dict(candidate, intake_id=intake['obs_id'], intake_sha256=intake['intake_sha256']))

    return factory._run_enrolled(store, task_id, request_id, request, seconds, enrollment, factory.POLICY, build)
