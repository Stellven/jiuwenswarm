"""Lower a request-scoped CCv2 decision into an immutable verification-width build."""
from pathlib import Path

from jiuwenswarm.ccv2.ccv2 import Host
from . import cc_selection, engine_source_candidate as source
from .engine_experiment import valid_digest
from .store import Store


def replay(home, policy):
    """Resolve the registration again, including the qualification and native release hash."""
    task, request, arg = policy['task_id'], policy['request_id'], policy['argument']
    with Store(Path(home) / 'factory') as store:
        registration = cc_selection.resolve(store, task, request)
        if (not registration or registration['release'] != policy['release'] or registration['cc'] != policy['cc']
                or registration['qualification']['primary_operation'] != policy['operation']):
            raise ValueError('Optimization does not match its request-scoped release')
        proposal_id = store.read(task, request)['values']['rsi_proposal_id']
        proposal = store.read(task, proposal_id)['values']
        finding = store.read(task, proposal['finding_id'])['values']
        if (finding['argument'] != arg or finding['report_sha256'] != policy['report_sha256']
                or proposal['mode'] != 'new' or finding['mode'] != 'ngram-mod'):
            raise ValueError('CC inputs differ from the admitted parent evidence')
        host = Host(store.home / 'ccstore', session_grants=['process.exec'])
        result = host.call(policy['release'], policy['operation'], {'argument': arg}, grants=['process.exec'])
        value = result['outputs']['result']
        if type(value) is not int or value != policy['width']:
            raise ValueError('Native CC did not reproduce the verification width')


def edits(policy):
    arg, width = policy['argument'], policy['width']
    if (policy['schema'] != 'factory.verification-width/1' or type(width) is not int or
            set(policy) != {'schema', 'width', 'argument', 'cc', 'operation', 'task_id', 'request_id',
                            'report_sha256', 'qualification_sha256', 'release'}
            or any(not valid_digest(policy[k]) for k in ('report_sha256', 'qualification_sha256', 'release'))
            or set(arg) != {'drafted', 'accepted', 'current', 'limit'} or any(type(v) is not int for v in arg.values())
            or not 2 <= arg['current'] <= 8 or not 8 < width <= arg['limit'] <= 16
            or not 0 <= arg['accepted'] <= arg['drafted'] or not arg['drafted']):
        raise ValueError('Expected a measured decision within the expanded verification range')

    # The parent already implements the original 2..8 range. Add only the
    # qualified decimal value, matching the entire string in both locations.
    def match(name):
        return ' && '.join([name, *(f"{name}[{i}] == '{c}'" for i, c in enumerate(str(width))),
                            f"{name}[{len(str(width))}] == '\\0'"])

    snapshots = r"if (batch && batch[0] >= '2' && batch[0] <= '8' && batch[1] == '\0') {"
    cap = r"return value && value[0] >= '2' && value[0] <= '8' && value[1] == '\0'"
    return [
        dict(path='common/common.cpp', before=snapshots,
             after=f"if ({match('batch')}) {{ max_snapshots = {width-1}; }} else " + snapshots),
        dict(path='tools/server/server-context.cpp', before=cap,
             after=f"if ({match('value')}) {{ return {width-1}; }}\n                    " + cap),
    ]


def lower(path, pin, settings, proof):
    evidence = proof['evidence']
    policy = dict(schema='factory.verification-width/1', argument=evidence['argument'],
                  report_sha256=evidence['report_sha256'], qualification_sha256=proof['ref']['sha256'],
                  **{k: proof[k] for k in ('cc', 'operation', 'release', 'width', 'task_id', 'request_id')})
    if settings['ceiling'] != policy['argument']['limit']:
        raise ValueError('Width enrollment changed')
    changes = edits(policy)
    replay(settings['home'], policy)
    for change in changes:
        context = source.source_context(path, change['path'], parent_config_sha256=pin)
        if context['content'].count(change['before']) != 1:
            raise ValueError('Unsupported verification implementation in parent')
        change.update(before_sha256=context['before_sha256'])
    return dict(schema=source.CC_SCHEMA, parent_head_tree=context['parent_head_tree'],
                edits=changes, optimization=policy)


def launch(policy, spec, argv, env):
    edits(policy)
    if (not spec or spec['mode'] != 'ngram-mod' or spec['exact'] is not False or
            spec['batch'] != policy['argument']['current'] or env['LLAMA_M6_MAMBA_SPEC_BATCH'] != str(spec['batch'])):
        raise ValueError('Optimization requires the matching non-exact ngram-mod parent recipe')
    pos = argv.index('--spec-ngram-mod-n-max') + 1
    if argv[pos] != str(spec['batch'] - 1):
        raise ValueError('Unexpected draft limit')
    argv[pos] = str(policy['width'] - 1)
    env['LLAMA_M6_MAMBA_SPEC_BATCH'] = str(policy['width'])


def observed_effect(policy, verification):
    edits(policy)
    observed = verification.get('observed_verification_batches', [])
    return {
        'release': policy['release'], 'operation': policy['operation'],
        'qualification_sha256': policy['qualification_sha256'],
        'request_id': policy['request_id'], 'planned_width': policy['width'],
        'observed_verification_batches': observed,
        'exercised': policy['width'] in observed,
        'partial_acceptance_steps': verification['partial_acceptance_steps'],
    }
