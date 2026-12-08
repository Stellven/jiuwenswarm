"""Export the official report, original attachments and a receipt-bearing readable copy."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from .lab_mailbox import FILE_NAME, canonical
from .lab_observed_report import RAW, RUNTIME, MAX_OBSERVATION, observed_checks, render_report
from .store import NotFound, Store


def _stored_receipt(manager, task, rid):
    """Prefer durable Factory evidence, even after the Spark mailbox has gone offline."""
    store = manager.store
    try:
        observation = store.read(task, rid + ':report')
    except NotFound:
        status = manager.report(task, rid)
        if status.get('report') is None:
            return status, None
        observation = store.read(task, status['evidence_id'])
    return read_received_report(store, task, rid, observation)


def read_received_report(store, task, rid, observation):
    """Read the verified stored envelope linked by this Manager observation."""
    aid = rid + ':report.json'
    values = observation['values']
    if observation['kind'] != 'lab_report' or values['request_id'] != rid or aid not in observation['source_artifacts']:
        raise ValueError('Stored observation belongs to another report')
    envelope = json.loads(store.artifact_bytes(task, aid))
    if envelope['request_id'] != rid or envelope['type'] != 'report' or envelope['sender'] != 'lab':
        raise ValueError('Stored envelope differs from the received Lab report')
    body = envelope['body']
    digest = hashlib.sha256(canonical(body).encode()).hexdigest()
    return dict(request_id=rid, state='reported', published=True, valid=values['valid'], problems=values['problems'],
                evidence_id=observation['obs_id'], report=values, report_message_id=envelope['id'],
                report_artifact_id=aid, report_sha256=digest), envelope


def _copy_artifact(store, task, artifact_id, ref, directory):
    record = store.read_artifact(task, artifact_id)
    name = ref['name']
    if not FILE_NAME.fullmatch(name) or any(ref[k] != record[k] for k in ('sha256', 'size')):
        raise ValueError(f'files/{name}: stored identity differs')
    path = directory / name
    digest = hashlib.sha256()
    with (store.home / record['location']).open('rb') as source, path.open('xb') as target:
        for chunk in iter(lambda: source.read(1 << 20), b''):
            digest.update(chunk)
            target.write(chunk)
    if path.stat().st_size != ref['size'] or digest.hexdigest() != ref['sha256']:
        raise ValueError(f'files/{name}: exported bytes differ')
    return path


def _export_spark_custody(store, task, rid, package, evidence_id, refs, directory):
    """Export the Manager's native verification record separately from its schema receipt."""
    from ..lab_agent.journal import canonical as spark_bytes
    try:
        data = store.artifact_bytes(task, rid + ':spark-custody.json')
    except NotFound:
        return 'Native Spark evidence verification has no stored custody receipt for this request.'
    record = json.loads(data)
    verified, ack = record['receipt'], record['ack']
    expected = dict(request_id=rid, evidence_id=evidence_id,
                    attempt_id=package['lab_task']['extensions']['spark.agent-v1']['attempt_id'],
                    package_sha256=hashlib.sha256(spark_bytes(package)).hexdigest(),
                    manifest_sha256=refs['spark-manifest.json']['sha256'],
                    report_sha256=refs['spark-report.json']['sha256'], schema='spark-agent.muk-receipt/1')
    if 'report.md' in refs:
        expected['readable_sha256'] = refs['report.md']['sha256']
    if (any(verified.get(key) != value for key, value in expected.items()) or
            ack != dict(schema='spark-agent.ack/1', attempt_id=verified['attempt_id'],
                        manifest_sha256=verified['manifest_sha256'],
                        receipt_sha256=hashlib.sha256(spark_bytes(verified)).hexdigest())):
        raise ValueError('Stored Spark custody receipt differs from this request or its attachments')
    (directory / 'spark-custody.json').write_bytes(data)
    return 'The Manager independently verified the stored native evidence. [Spark custody receipt](spark-custody.json).'


def _write_view(manager, task, rid, directory):
    store = manager.store
    receipt, envelope = _stored_receipt(manager, task, rid)
    (directory / 'receipt.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if envelope is None or not receipt['valid']:
        retained = []
        if envelope is not None:
            (directory / 'received-envelope.json').write_text(canonical(envelope), encoding='utf-8')
            # A rejected claim may still have intact, already ingested evidence. Preserve only those bytes.
            sources = set(store.read(task, receipt['evidence_id'])['source_artifacts'])
            for ref in envelope['files']:
                aid = f"{rid}:file:{ref['sha256'][:16]}:{ref['name']}"
                if aid in sources:
                    destination = directory / 'files'
                    destination.mkdir(exist_ok=True)
                    path = _copy_artifact(store, task, aid, ref, destination)
                    retained.append(f"- [{path.name}](files/{path.name}) · SHA-256 `{ref['sha256']}`.")
        reason = receipt.get('note') or 'The Manager rejected the incoming report.'
        problems = '\n'.join(f'- {problem}' for problem in receipt.get('problems', []))
        view = (f"# Lab request {rid}\n\nMailbox state **{receipt['state']}**. {reason}\n\n{problems}\n\n"
                "There is no accepted experiment result for this request. See [Manager receipt](receipt.json).\n")
        if retained:
            view += '\nRetained attachments from the rejected message\n\n' + '\n'.join(retained) + '\n'
        (directory / 'report.md').write_text(view, encoding='utf-8')
        return receipt
    report = envelope['body']
    observation = store.read(task, receipt['evidence_id'])
    package = json.loads(store.artifact_bytes(task, 'lab-package:' + report['package_id']))
    if report['request_id'] != rid or package['origin']['task_id'] != task or package['package_id'] != report['package_id']:
        raise ValueError('Official report and stored package are not correlated')
    refs = {ref['name']: ref for ref in receipt['report']['files']}
    if len(refs) != len(report['files']) or set(refs) != {r['name'] for r in report['files']}:
        raise ValueError('Official report and receiving attachment inventory differ')
    dest = directory / 'files'
    dest.mkdir()
    observations = {}
    for row in report['files']:
        name = row['name']
        ref = refs[name]
        if not FILE_NAME.fullmatch(name) or ref['artifact_id'] not in observation['source_artifacts']:
            raise ValueError('Invalid stored artifact reference')
        if any(row[k] != ref[k] for k in ('sha256', 'size')):
            raise ValueError(f'files/{name}: integrity metadata differs')
        path = _copy_artifact(store, task, ref['artifact_id'], row, dest)
        if name in (RUNTIME, RAW, 'spark-manifest.json', 'spark-report.json'):
            if name in (RUNTIME, RAW) and not observed_checks(package):
                continue
            if name.startswith('spark-') and not package['lab_task'].get('extensions', {}).get('spark.agent-v1'):
                continue
            from ..lab_agent.evidence import MAX_METADATA
            limit = MAX_METADATA if name.startswith('spark-') else MAX_OBSERVATION
            if row['size'] > limit:
                raise ValueError(f'files/{name}: metadata exceeds the supported read bound')
            observations[name] = path.read_bytes()
    # The original sender document was verified against the official inventory above.
    # Only the receipt-bearing view uses the installed renderer; old signed bytes stay intact.
    (directory / 'report.json').write_text(canonical(report), encoding='utf-8')
    (directory / 'package.json').write_text(canonical(package), encoding='utf-8')
    manifest = json.loads(observations.get('spark-manifest.json', b'{}'))
    from .lab_report_markdown import native_response_reader
    native_response = native_response_reader(manifest, report['files'], lambda name, _: (dest / name).open('rb'),
                                             received=True)
    markdown = render_report(report, package, observations, receipt, native_response=native_response)
    if 'spark-manifest.json' in observations and 'spark-report.json' in observations:
        custody = _export_spark_custody(store, task, rid, package, receipt['evidence_id'], refs, directory)
        markdown += '\n' + custody + '\n'
    (directory / 'report.md').write_text(markdown, encoding='utf-8')
    return receipt


def export_received_report(manager, task_id, request_id, output):
    """Publish a new local directory only after complete, verified retrieval."""
    destination = Path(output).absolute()
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / 'export'
        staged.mkdir(mode=0o700)
        receipt = _write_view(manager, task_id, request_id, staged)
        destination.mkdir(mode=0o700)  # Claim this name exclusively, including competing exports.
        try:
            staged.replace(destination)
        except OSError:
            destination.rmdir()
            raise
    return receipt


def main(argv=None):
    from .lab_manager import LabManager
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', required=True, type=Path, help='existing Manager Factory home')
    parser.add_argument('--task', required=True)
    parser.add_argument('--request', required=True)
    parser.add_argument('--output', required=True, type=Path, help='a new directory in an existing parent')
    args = parser.parse_args(argv)
    if not (args.home / 'factory.sqlite').is_file():
        parser.error('Factory home must contain an existing store')
    with Store(args.home) as store:
        export_received_report(LabManager(store, route='mailbox'), args.task, args.request, args.output)


if __name__ == '__main__':
    main()
