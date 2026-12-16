"""Verify an optional, prior decode screen from the Manager's retained Store."""
from .evidence_digest import strict_json
from .lab_mailbox import REQUEST_ID
from .lab_manager import read_report_file, return_problems
from .lab_report_custody import read_received_report
from .release import digest_of
from .store import FactoryError


def require_screen(store, task_id, request_id, image_id, model_sha256, contexts):
    """The operator pins the format-2 task and request in the resident contract."""
    if (not isinstance(task_id, str) or not task_id or not isinstance(request_id, str)
            or not REQUEST_ID.fullmatch(request_id)):
        raise ValueError('Expected a prior decode screen task and Lab request ID')
    try:
        # Deployments without the optional screen must never treat a pass flag as proof.
        from .lab_control.decode_evidence import validate_attachment
    except ImportError as exc:
        raise ValueError('The requested decode screen verifier is unavailable') from exc

    try:
        observed = store.read(task_id, request_id + ':report')
        receipt, envelope = read_received_report(store, task_id, request_id, observed)
        values = receipt['report']
        if (observed['host_run'].get('by') != 'lab_manager' or receipt['valid'] is not True
                or values['verdict'] != 'screening_pass' or values['outcome'] != 'completed'):
            raise ValueError('A verified Manager decode screening_pass is required')

        package_id = values['package_id']
        key = 'lab-package:' + package_id
        sent = store.read(task_id, request_id + ':request')
        package = strict_json(store.artifact_bytes(task_id, key))
        body = envelope['body']
        if (sent['kind'] != 'lab_request' or key not in sent['source_artifacts']
                or sent['values']['request_id'] != request_id or sent['values']['package_id'] != package_id
                or sent['values']['package_sha256'] != digest_of(package) or package['package_id'] != package_id
                or package['origin']['task_id'] != task_id or body['outcome'] != 'completed'
                or return_problems(body, package, request_id, envelope['files'])):
            raise ValueError('The retained decode report differs from its sealed request')

        release = package['release']
        members = release['document']['pack']['members']
        plan = package['lab_task']['extensions']['factory.lab-control']
        if (release['digest'] != digest_of(release['document']) or len(members) != 1
                or members[0]['sha256'] != model_sha256 or plan['decode_screen']['candidate_image_id'] != image_id):
            raise ValueError('The decode screen used another candidate image or weight digest')
        requests = package['contract']['document']['workload']['requests']
        windows = {(r['id'], r['params']['prompt'], r['params']['n_predict']) for r in requests}
        if not contexts or any((c['id'], c['prompt'], c['n_predict']) not in windows for c in contexts):
            raise ValueError('The decode screen did not cover every resident prompt and token window')

        # Match the sealed server launch, including the context available to its single sequence.
        candidate, = [arm['id'] for arm in package['contract']['document']['arms'] if arm['role'] == 'candidate']
        argv = release['document']['launch']['arms'][candidate]['argv']
        sizes = []
        for i, arg in enumerate(argv):
            flag, sep, value = arg.partition('=')
            if flag in ('-c', '--ctx-size'):
                sizes.append(int(value if sep else argv[i + 1]))
        if len(sizes) != 1 or any(c['n_ctx'] != sizes[0] for c in contexts):
            raise ValueError('The prior decode screen must pin the same context size')

        refs = {ref['name']: ref for ref in envelope['files']}

        def read_file(name, limit):
            ref = refs[name]
            aid = f"{request_id}:file:{ref['sha256'][:16]}:{name}"
            if aid not in observed['source_artifacts']:
                raise ValueError('Missing Manager custody for a decode screen attachment')
            artifact = store.read_artifact(task_id, aid)
            return read_report_file(store.home / artifact['location'], ref, limit)

        validate_attachment(body, package, read_file)
        return dict(task_id=task_id, request_id=request_id, package_id=package_id,
                    report_sha256=receipt['report_sha256'], plan_sha256=plan['plan_sha256'])
    except (FactoryError, OSError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError('Missing or invalid retained decode screen evidence') from exc
