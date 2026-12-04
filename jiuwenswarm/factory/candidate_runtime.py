"""Host runtime observations that match an exact review subject and dispatch."""
import json

KIND = 'candidate_runtime_probe'
HOST_RUN = {'by': 'factory_runtime_probe', 'module': __name__}


def match_runtime_probes(store, task_id, node_id, binding, subjects, reserved=None):
    """Return verified manifests only for matching source diffs and trusted host probe records."""
    host = getattr(store, '_store', store)
    if reserved is not None and not reserved:
        return []
    query = ('SELECT obs_id, "values", source_artifacts, host_run, limitations FROM observations '
             'WHERE task_id=? AND kind=? AND json_extract("values", \'$.node_id\')=? '
             'AND json_extract("values", \'$.binding\')=?')
    params = [task_id, KIND, node_id, binding]
    if reserved is not None:
        query += ' AND obs_id IN (SELECT value FROM json_each(?))'
        params.append(json.dumps(reserved))
    rows = host._db.execute(query + ' ORDER BY rowid DESC', params)
    matched = []
    for obs_id, raw, refs, provenance, limitations in rows:
        if json.loads(provenance) != HOST_RUN:
            continue
        record = json.loads(raw)
        subject = subjects.get(record.get('output')) or {}
        if (not subject.get('diff_sha256') or
                any(record.get(k) != subject.get(k) for k in ('head', 'diff_sha256'))):
            continue
        artifacts = []
        for artifact_id in json.loads(refs):
            evidence = store.read_artifact(task_id, artifact_id)
            artifacts.append({key: evidence[key] for key in ('artifact_id', 'sha256', 'size', 'media_type')})
        if artifacts:
            matched.append(dict(obs_id=obs_id, output=record['output'], head=record['head'],
                                diff_sha256=record['diff_sha256'], binding=binding,
                                summary=record['summary'], artifacts=artifacts, limitations=limitations))
        if len(matched) == 4:
            break
    if reserved is not None and [row['obs_id'] for row in matched] != list(reserved):
        raise ValueError('Reserved runtime evidence no longer matches the review subject')
    return matched


def match_operator_source_edits(store, task_id, node_id, checkout, versions):
    """Recover explicitly attributed Workbench CAS receipts for exact candidate file versions."""
    host = getattr(store, '_store', store)
    rows = host._db.execute(
        'SELECT obs_id, "values", source_artifacts, host_run FROM observations '
        'WHERE task_id=? AND kind=? AND json_extract("values", \'$.node_id\')=? '
        'AND json_extract("values", \'$.checkout\')=? ORDER BY rowid DESC',
        (task_id, 'operator_source_workbench_repair', node_id, str(checkout)))
    matched = []
    remaining = {path: row.get('candidate_sha256') for path, row in versions.items()}
    for obs_id, raw, refs, provenance in rows:
        if json.loads(provenance) != {'by': 'operator', 'module': 'jiuwenswarm.factory.source_workbench'}:
            continue
        record = json.loads(raw)
        name = record.get('path')
        before, after = record.get('expected_sha256'), record.get('result_sha256')
        version = versions.get(name, {})
        if not after or remaining.get(name) != after or 'expected_sha256' not in record:
            continue
        if before is None and version.get('base_sha256') is not None:
            continue
        attachments = [store.read_artifact(task_id, aid) for aid in json.loads(refs)]
        if [r['sha256'] for r in attachments] != ([before, after] if before is not None else [after]):
            continue
        matched.append(dict(obs_id=obs_id, path=name, preimage_sha256=before, result_sha256=after,
                            matches_current_file=after == version['candidate_sha256'],
                            operator_assisted=True, artifacts=[r['artifact_id'] for r in attachments]))
        remaining[name] = before
        if len(matched) == 8:
            break
    return matched
