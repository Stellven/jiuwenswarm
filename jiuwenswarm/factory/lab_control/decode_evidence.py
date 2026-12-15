"""Recompute a decode shortlist decision from the report's verified attachments."""
import base64
import hashlib
from pathlib import PurePosixPath

from ..evidence_digest import strict_json
from ..release import pack_identity
from .decode_screen import ARTIFACT, _require, validate_release, validate_task
from .history import canonical


def _same(actual, expected, description):
    # JSON booleans cannot stand in for counts or token IDs.
    _require(canonical(actual) == canonical(expected), f'{description} differs from the sealed execution')


def _replay_request(row, request, marker, full_log, paired):
    tokenization = row['tokenize']
    params = request['params']
    _require(row['request_id'] == request['id'] and row['http_status'] == tokenization['http_status'] == 200,
             'missing native request completion')
    _same(tokenization['wire_request'], dict(content=params['prompt'], add_special=True), 'tokenization input')
    tokens = strict_json(base64.b64decode(tokenization['response_body_base64'], validate=True))['tokens']
    _same(row['input_ids'], tokens, 'prompt tokens')
    wire = dict(params, prompt=tokens, cache_prompt=True, stream=True, return_tokens=True, id_slot=0)
    _same(row['wire_request'], wire, 'decode request')
    replay = dict(events=row['events'])
    elapsed = 0
    for event in replay['events']:
        now = event['elapsed_ns']
        _require(type(now) is int and now >= elapsed, 'invalid stream timing')
        elapsed = now
    paired._parse_completion(wire, replay)
    for field in ('output_ids', 'complete', 'final', 'cached_prompt_tokens'):
        _same(row[field], replay[field], field)
    logs = row['request_logs']
    _require(isinstance(logs, list) and logs and all(isinstance(log, str) and log in full_log for log in logs),
             'missing or inconsistent request logs')
    _same(row['activation_marker'], any(marker in log for log in logs), 'request activation')
    return elapsed


def _check_launch(launch, sealed, arm):
    """The Agent expands the pack mount and selects the loopback listener at execution."""
    argv = sealed['arms'][arm]['argv']
    if PurePosixPath(argv[0]).name == 'llama-server':
        argv = argv[1:]
    expected = [arg.replace('{pack}/', '/pack/').replace('{pack}', '/pack') for arg in argv]
    actual = launch['effective_argv']
    _require(launch['execution_mode'] == 'docker_oci' and launch['pack_mount_target'] == '/pack'
             and launch['launch_digest'] == sealed['digest'] and launch['launch_arm'] == arm
             and actual[:-1] == expected + ['--host', '127.0.0.1', '--port']
             and actual[-1].isdecimal() and 0 < int(actual[-1]) <= 65535, 'unverified launch settings')


def validate_attachment(report, package, read_file):
    """Only completed, matching, full-length three-arm traces can earn screening_pass."""
    from deploy.lab_agent import activation_parity_prefix as paired

    contract, task = package['contract'], package['lab_task']
    plan = validate_task(task, contract['document'], contract['sha256'])
    document = package['release']['document']
    validate_release(task, contract['document'], document)
    settings, roles, requests = paired._fixture(package)
    proof = strict_json(read_file(ARTIFACT, 16 << 20))
    for field, expected in dict(
        schema='factory.lab-activation-parity-prefix/1', request_id=report['request_id'], execution_mode='docker_oci',
        package_id=package['package_id'], contract_sha256=contract['sha256'], plan_sha256=plan['plan_sha256'],
        tests=task['tests'], fixture=settings, gate_policy='bit_exact', parity_reference='baseline',
        release_digest=package['release']['digest'], launch_digest=document['launch']['digest'],
        pack=pack_identity(document['pack']), admission_id=report['admission']['admission_id'],
        engine_manifest_digest=document['engine']['manifest']['digest'],
    ).items():
        _same(proof[field], expected, field)
    elapsed = proof['elapsed_ns']
    _require(type(elapsed) is int and 0 < elapsed <= plan['decode_screen']['time_budget_s'] * 10**9,
             'missing or over-budget gate timing')
    _require('diagnostic' not in proof and 'warmed_benchmark' not in proof
             and not report['results'] and not report['not_run']
             and report['setup']['profile'] == contract['document']['target']['profile'],
             'unexpected diagnostic, benchmark or target')
    arms = proof['arms']
    _require(set(arms) == {'baseline', 'candidate', 'opt_out'}, 'expected three isolated arms')
    containers = {row['launch']['container_id'] for row in arms.values()}
    _require(len(containers) == 3 and all(isinstance(key, str) and key for key in containers), 'arms must be isolated')
    stream_ns = 0
    for role, row in arms.items():
        arm = roles['baseline' if role == 'baseline' else 'candidate']
        image = plan['decode_screen']['baseline_image_id' if role == 'baseline' else 'candidate_image_id']
        launch = row['launch']
        _require(row['image_id'] == launch['image_id'] == image and row['arm'] == arm, f'{role} launch mismatch')
        _check_launch(launch, document['launch'], arm)
        _same(row['env_override'], {settings['env_gate']: '1' if role == 'candidate' else '0'}, 'gate setting')
        log_name = f'llama-server-{role}.log'
        log = read_file(log_name, 16 << 20)
        _require(row['log'] == log_name and row['log_sha256'] == hashlib.sha256(log).hexdigest(),
                 f'{role} log mismatch')
        full_log = log.decode(errors='replace')
        markers = paired._marker_lines(full_log, settings['marker'])
        _same(row['marker_in_full_log'], bool(markers), 'activation log')
        counter = settings.get('activity_counter')
        if counter:
            _same(row['activity_counter'], counter, 'activity counter')
            startup = row['startup_marker_lines']
            _require(isinstance(startup, list) and markers[:len(startup)] == startup, 'inconsistent startup log')
            witnesses = paired._activity_witnesses(counter, startup, markers)
            _same(row['activity_witnesses'], witnesses, 'counter witnesses')
        else:
            _require('activity_counter' not in row and 'activity_witnesses' not in row, 'undeclared activity counter')
        _require(set(row['requests']) == {req['id'] for req in requests}, 'incomplete prompt coverage')
        for request in requests:
            stream_ns += _replay_request(row['requests'][request['id']], request, settings['marker'], full_log, paired)
        fresh, extended = (row['requests'][req['id']]['input_ids'] for req in requests)
        _require(len(extended) > len(fresh) and extended[:len(fresh)] == fresh, 'prompt token prefix changed')
    _require(0 < stream_ns <= elapsed, 'stream duration exceeds gate timing')
    checks, parity, reuse = paired._decode_screen_proofs(arms, requests)
    _same(proof['exact_prefix_reuse_by_arm'], reuse, 'prefix reuse')
    selected = {test['check']: checks[test['check']] for test in task['tests']}
    _same(proof['checks'], selected, 'check evidence')
    _same(proof['parity_by_request'], parity, 'greedy parity')
    expected = sorted((test['id'], arm, test['check'], selected[test['check']]['verdict'])
                      for test in task['tests'] for arm in test['arms'])
    actual = sorted((row['test_id'], row.get('arm', ''), row['check'], row['verdict']) for row in report['checks'])
    _require(actual == expected and all(row['verdict'] == 'pass' for row in selected.values()),
             'completed report lacks a verified check on every required arm')
