"""What the scheduler agent reads before it finalizes one node, and what it reads on demand. Pure reads.

``finalize_brief`` (``factory.scheduler.brief``) gives the scheduler as much of the run as it can use:

* ``task``: the task record and the full task contract (purpose, scope, arms, workload, measurement,
  correctness, acceptance, limits, execution, provenance), and every node contract of its revision;
* ``plan``: every node of the task graph, with this node marked, and this node's direct neighbours;
* ``briefing``: the planner's notes for this node (node contract field ``briefing``);
* ``preliminary``, ``draft_final`` and ``inputs`` (as before);
* ``limits_left`` for this node and ``budget_left`` for the run;
* ``upstream``: for each done node, its admitted final contract with rationale and diff, its accepted node checks
  in full, the evidence records it cites and its capped runs;
* ``history``: operator records, refused proposals, earlier finals and failures, and this node's scheduler
  turns, outcomes, capsule requests and replans;
* Capsule sign-off and node verdict histories by node, including pinned release identities;
* ``machine``: the machine state file and the job queue (this task's attempts and the shared jobq);
* ``capsules``: for each capsule the scheduler may bind, its cc.yaml, docs (SKILL.md and its skill and method
  materials), capability audiences and result fields, eligible checker rows by output, verification units, file list
  and where this run bound it before.

Every file and record is bounded (``FILE_CHARS``, ``RECORD_CHARS``); a cut one says so and names the call that
reads it whole: ``factory.scheduler.capsule`` for capsule files, ``factory.scheduler.evidence`` for records. The
whole brief, serialized as UTF-8 JSON, is kept under ``BRIEF_CHARS`` bytes: first by tightening those bounds step by
step (``trimmed`` says how far), then by paging history and upstream detail, oldest first (``paged`` lists what
was left out and how to read it). Required context includes the preliminary contract, input identities and, on
a revise turn, the failure and the contracts being revised. ``bounds.over_budget`` reports when it cannot fit.

``inputs`` resolve against this node's own graph dependencies and the accepted output each done dependency cites
(``node_check.accepted_output``); a sibling implementing the same contract does not count.
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import time

FILE_CHARS = 60000           # one capsule file in the brief, and one read of factory.scheduler.capsule
RECORD_CHARS = 8000          # one evidence record or check detail in the brief
BRIEF_CHARS = 400000         # the whole brief, in bytes of UTF-8 JSON
MODEL_BRIEF_BYTES = 15 * 1024
READ_CHARS = 200000          # one read of factory.scheduler.evidence
LIST_LIMIT = 500             # files listed per capsule
VERIFICATION_SCOPE_LIMIT = 600  # one capsule selection preview
QUEUE_LIMIT = 40             # jobs listed from the shared queue
# Bounds tried in order until the brief fits BRIEF_CHARS: per capsule file, per record of this node and its direct
# predecessors, per record of the other done nodes. The other nodes' records shrink first, the capsule docs last. A
# file bound of 0 keeps a capsule's file list and verification units and leaves its doc texts to factory.scheduler.capsule.
LEVELS = ((FILE_CHARS, RECORD_CHARS, RECORD_CHARS), (FILE_CHARS, RECORD_CHARS, 3000), (FILE_CHARS, RECORD_CHARS, 1200),
          (20000, 4000, 800), (6000, 2000, 500), (2000, 1000, 300), (0, 600, 200))
SKIP_PARTS = {'.git', '.venv', '__pycache__', '.pytest_cache', '.cc-state', '.mypy_cache', '.ruff_cache'}


# -- bounded values ------------------------------------------------------------------------------------------

def _size(value):
    """Serialized size in bytes (UTF-8 JSON), the unit the brief budget is enforced in."""
    return len(json.dumps(value, ensure_ascii=False, default=str).encode('utf-8'))


def _cut_text(text, limit, how):
    text = '' if text is None else str(text)
    if len(text) <= limit:
        return dict(text=text)
    return dict(text=text[:limit], cut=f'Cut at {limit} of {len(text)} characters. {how}')


def _bounded(value, limit, how):
    """The value itself when its JSON fits ``limit``, else a cut JSON preview that says how to read it whole."""
    if _size(value) <= limit:
        return value
    text = json.dumps(value, ensure_ascii=False, default=str)
    return dict(preview=text[:limit], cut=f'Cut at {limit} of {len(text)} characters of JSON. {how}')


def _evidence_how(record_id):
    return f'Read it whole with factory.scheduler.evidence {{"id": "{record_id}"}}.'


# -- capsules ------------------------------------------------------------------------------------------------

def ccs_root():
    from .capsules import CCS
    return CCS


def _read_text(path):
    return path.read_bytes().decode('utf-8', errors='replace').replace('\r\n', '\n')


def _roles(folder):
    try:
        return json.loads(_read_text(folder / 'roles.json')).get('materials') or {}
    except (OSError, ValueError, AttributeError):
        return {}


def doc_paths(folder, declaration):
    """The capsule's own docs in reading order: SKILL.md, then its skill materials, then its method materials."""
    paths = ['SKILL.md'] if (folder / 'SKILL.md').is_file() else []
    materials, roles = declaration.get('materials') or {}, _roles(folder)
    for role in ('skill', 'method'):
        paths += [str(m['path']) for name, m in materials.items()
                  if (roles.get(name) or {}).get('kind') == role and isinstance(m, dict) and m.get('path')]
    if not paths:
        paths = [name for name in ('METHOD.md', 'README.md') if (folder / name).is_file()]
    return list(dict.fromkeys(p for p in paths if (folder / p).is_file()))


def doc_purpose(folder, declaration):
    """A one-paragraph purpose from the capsule's first doc: its front-matter description or first paragraph."""
    for relative in doc_paths(folder, declaration)[:1]:
        try:
            text = _read_text(folder / relative)
        except OSError:
            return ''
        if text.startswith('---\n'):
            head, _, text = text[4:].partition('\n---')
            for line in head.splitlines():
                if line.startswith('description:'):
                    return line.partition(':')[2].strip()
        for block in text.split('\n\n'):
            block = block.strip()
            if block and not block.startswith(('#', '---', '```', '|')):
                return ' '.join(block.split())
    return ''


def _files(folder):
    rows = []
    for item in sorted(folder.rglob('*')):
        relative = item.relative_to(folder)
        if any(part in SKIP_PARTS for part in relative.parts) or item.is_symlink() or not item.is_file():
            continue
        rows.append(dict(path=relative.as_posix(), bytes=item.stat().st_size))
    return rows


def _verification(folder, declaration):
    """The capsule's verification unit documents, by path (VERIFICATION-UNITS.json and declared *VERIF*.json)."""
    paths = [str(m['path']) for m in (declaration.get('materials') or {}).values()
             if isinstance(m, dict) and str(m.get('path', '')).endswith('.json') and 'VERIF' in str(m['path']).upper()]
    if (folder / 'VERIFICATION-UNITS.json').is_file():
        paths.append('VERIFICATION-UNITS.json')
    found = {}
    root = folder.resolve()
    for relative in dict.fromkeys(paths):
        try:
            target = folder / relative
            if target.is_symlink() or not target.resolve().is_relative_to(root):
                continue
            found[relative] = json.loads(_read_text(target))
        except (OSError, ValueError):
            continue
    return found


def _unit_names(documents):
    names = []
    for document in documents.values():
        for unit in (document.get('units') or []) if isinstance(document, dict) else []:
            name = unit.get('id') if isinstance(unit, dict) else unit if isinstance(unit, str) else None
            if name and name not in names:
                names.append(name)
    return names


def _verification_scope(cc_id, documents):
    """Project package declarations without inferring that the checks ran."""
    scope = {}
    for path, document in documents.items():
        if not isinstance(document, dict):
            continue
        summary = {key: document[key] for key in ('scope', 'runtime_qualified', 'limits') if key in document}
        units = document.get('units')
        if isinstance(units, list):
            claims = [{key: unit[key] for key in ('id', 'capabilities', 'claim', 'execution_requirements', 'limits')
                       if key in unit}
                      for unit in units if isinstance(unit, dict) and unit.get('id')]
            if claims:
                summary['units'] = claims
        if summary:
            scope[path] = summary
    return _bounded(scope, VERIFICATION_SCOPE_LIMIT,
                    f'Read the listed material with factory.scheduler.capsule {{"id": "{cc_id}", "path": "<file>"}}.')


def _checker_tool_rows(declaration, roles, node, release):
    from .node_contract import candidate_input_problem
    from .node_check import RetiredVerifier, _require_active_release

    prior = {(output, row['tool']): row for bound in node.get('ccs', []) if bound['cc'] == declaration['id']
             for row in bound['checker']['tools'] for output in row['outputs']}
    result = {out['name']: [] for out in node['outputs']}
    for capability, role in roles.items():
        if role['for'] != 'checker':
            continue
        if release:
            try:
                _require_active_release(release, capability)
            except RetiredVerifier:
                continue
        tool = f'{declaration["id"]}.{capability}'
        gives = declaration['capabilities'][capability].get('gives', {})
        for out in node['outputs']:
            name = out['name']
            row = prior.get((name, tool), dict(tool=tool, outputs=[name]))
            # Stage-less tool rows require a done verdict. Staged rows may use verified.
            if ('done' in gives or row.get('stage') and 'verified' in gives) and not candidate_input_problem(
                    out['kind'], dict(row, verifier=tool), declaration):
                result[name].append(row)
    return result


def capsule_view(cc_id, entry, file_chars=FILE_CHARS, *, node=None, summary=False):
    """One capsule as the scheduler reads it in the brief."""
    from jiuwenswarm.ccv2.roles import read_audience_roles
    from .cc_declaration import parse_declaration
    from .cc_roles import release_kit

    folder = ccs_root() / entry['folder']
    how = 'Read it whole with factory.scheduler.capsule {"id": "%s", "path": "%s"}.'
    text = _read_text(folder / 'cc.yaml')
    declaration = parse_declaration(text) or {}
    view = dict(entry)
    try:
        audience_roles = read_audience_roles(declaration, folder)['capabilities']
    except ValueError as exc:
        view['capability_evidence_unavailable'] = str(exc)[:300]
    else:
        runner = (entry.get('qualification_scope') or {}).get('native_runner')
        if runner:
            audience_roles = {name: role for name, role in audience_roles.items() if name == runner['operation']}
        if node is not None and not entry.get('origin_task'):
            try:
                release_kit(declaration, folder, 'checker')
            except ValueError as exc:
                view['checker_binding_unavailable'] = str(exc)[:300]
            else:
                view['checker_tools_by_output'] = _checker_tool_rows(declaration, audience_roles, node, entry.get('release'))
        if not summary:
            qualified = set(entry['capabilities']) if entry.get('release') else None
            view['capability_evidence'] = {
                name: dict(actor=role['for'] in ('actor', 'both') and (qualified is None or name in qualified),
                           checker=role['for'] in ('checker', 'both'),
                           result_fields=list(declaration['capabilities'][name].get('gives') or {}))
                for name, role in audience_roles.items()
            }
    units = _verification(folder, declaration)
    if scope := _verification_scope(cc_id, units):
        view['declared_verification_scope'] = scope
    if summary:
        return dict(view, reading=f'Read the capsule with factory.scheduler.capsule {{"id": "{cc_id}"}}.')
    roles = _roles(folder)
    view.update(cc_yaml=dict(path='cc.yaml', **_cut_text(text, max(file_chars, 2000), how % (cc_id, 'cc.yaml'))),
                materials={name: dict(path=m.get('path'), role=roles.get(name, 'unlisted'))
                           for name, m in (declaration.get('materials') or {}).items() if isinstance(m, dict)},
                verification_units=_unit_names(units),
                verification={path: _bounded(doc, max(file_chars, 2000), how % (cc_id, path)) for path, doc in units.items()},
                files=_files(folder)[:LIST_LIMIT])
    docs = []
    for relative in doc_paths(folder, declaration):
        try:
            body = _read_text(folder / relative)
        except OSError:
            continue
        if file_chars:
            docs.append(dict(path=relative, **_cut_text(body, file_chars, how % (cc_id, relative))))
        else:
            docs.append(dict(path=relative, chars=len(body), cut='Left out to keep the brief bounded. ' + how % (cc_id, relative)))
    view['docs'] = docs
    return view


def capsule_read(cc_id, path=None, offset=0):
    """factory.scheduler.capsule: the files of one catalog capsule, or one text file from it (FILE_CHARS from
    ``offset``). Read-only; the path stays inside the capsule folder."""
    from .scheduler import catalog, selected_catalog
    keys = ('FACTORY_HOME', 'FACTORY_TASK_ID', 'FACTORY_SCHEDULER_NODE_ID')
    if os.environ.get('FACTORY_AGENT_ROLE') == 'scheduler' and all(os.environ.get(k) for k in keys):
        from .store import Store
        home, task_id, node_id = (os.environ[k] for k in keys)
        with Store(home) as host:
            known = catalog(store=host, task_id=task_id)
            known.update(selected_catalog(host, task_id, node_id))
    else:
        known = catalog()
    if not isinstance(cc_id, str) or cc_id not in known:
        raise ValueError(f'Unknown capsule: {cc_id}')
    root = (ccs_root() / known[cc_id]['folder']).resolve()
    if path is None or path in ('', '.'):
        files = _files(root)
        return dict(id=cc_id, version=known[cc_id]['version'], files=files[:LIST_LIMIT],
                    **({'more_files': len(files) - LIST_LIMIT} if len(files) > LIST_LIMIT else {}))
    if not isinstance(path, str) or '\0' in path or '\\' in path:
        raise ValueError('path must be a relative path inside the capsule folder, with / separators')
    relative = PurePosixPath(path)
    if not relative.parts or relative.is_absolute() or '..' in relative.parts or ':' in relative.parts[0] \
            or any(part in SKIP_PARTS for part in relative.parts):
        raise ValueError('path must be a relative path inside the capsule folder')
    target = root.joinpath(*relative.parts)
    if target.is_symlink() or not target.is_file():
        raise ValueError(f'No file {path} in capsule {cc_id}')
    target = target.resolve()
    if not target.is_relative_to(root):
        raise ValueError('path must stay inside the capsule folder')
    data = target.read_bytes()
    if b'\0' in data[:8192]:
        raise ValueError(f'{path} is not a text file')
    text = data.decode('utf-8', errors='replace').replace('\r\n', '\n')
    return dict(id=cc_id, version=known[cc_id]['version'], path=relative.as_posix(), bytes=len(data),
                **_page(text, offset, FILE_CHARS))


def _page(text, offset, limit):
    if type(offset) is not int or offset < 0:
        raise ValueError('offset must be a nonnegative integer')
    page = dict(offset=offset, chars=len(text), text=text[offset:offset + limit])
    if offset + limit < len(text):
        page['next_offset'] = offset + limit
    return page


# -- evidence ------------------------------------------------------------------------------------------------

def evidence_read(store, task_id, record_id, offset=0):
    """factory.scheduler.evidence: one record of this task in full (an observation, artifact, attempt, decision),
    READ_CHARS from ``offset``. An artifact's text is its whole verified content, not the 64 KiB preview."""
    if not isinstance(record_id, str) or not record_id:
        raise ValueError('id must name a record of this task')
    record = store.read(task_id, record_id)
    if 'location' in record and 'sha256' in record:  # an artifact
        record.pop('text_preview', None)
        record.pop('preview_truncated', None)
        data = store.artifact_bytes(task_id, record_id)
        if b'\0' in data[:8192]:
            return dict(id=record_id, record=record, text=None, note='Binary artifact; only its record is shown.')
        return dict(id=record_id, record=record, **_page(data.decode('utf-8', errors='replace'), offset, READ_CHARS))
    text = json.dumps(record, ensure_ascii=False, indent=1, default=str)
    if offset == 0 and len(text) <= READ_CHARS:
        return dict(id=record_id, record=record)
    return dict(id=record_id, record_json=_page(text, offset, READ_CHARS))


def _record(host, task_id, record_id, limit):
    try:
        record = host.read(task_id, record_id)
    except Exception as exc:  # noqa: BLE001 - a missing record is reported, the brief goes on
        return dict(id=record_id, unavailable=str(exc)[:300])
    if 'text_preview' in record:
        media = str(record.get('media_type', ''))
        if media.startswith('text/') or media in ('application/json', 'application/x-ndjson'):
            record = dict(record, text_preview=record['text_preview'][:max(200, limit // 2)])
        else:  # a binary artifact: its record only
            record = {k: v for k, v in record.items() if k not in ('text_preview', 'preview_truncated')}
    return dict(id=record_id, record=_bounded(record, limit, _evidence_how(record_id)))


def _observations(host, task_id, kind):
    rows = host._db.execute('SELECT obs_id, "values", source_artifacts, created FROM observations WHERE task_id=? AND kind=? '
                            'ORDER BY created, rowid', (task_id, kind))
    return [(obs_id, json.loads(values), json.loads(artifacts or '[]'), created) for obs_id, values, artifacts, created in rows]


def _artifact_sizes(host, task_id, ids):
    out = {}
    for aid in ids:
        row = host._db.execute('SELECT size, media_type FROM artifacts WHERE task_id=? AND artifact_id=?',
                               (task_id, aid)).fetchone()
        out[aid] = dict(bytes=row[0], media_type=row[1]) if row else None
    return out


def capped_runs(host, task_id, node_id, limit):
    """The capped runs that named this node: recipe, arguments, outcome, time, memory, result and output files."""
    runs = []
    for obs_id, doc, artifacts, _ in _observations(host, task_id, 'capped_run'):
        if doc.get('node_id') != node_id:
            continue
        run = dict(id=obs_id, recipe=doc.get('recipe'), args=_bounded((doc.get('request') or {}).get('args'), limit,
                                                                    _evidence_how(obs_id)),
                   outcome=doc.get('outcome'), error=doc.get('error'), seconds=doc.get('seconds'),
                   memory_cap=doc.get('memory_cap'), peak_memory_bytes=doc.get('peak_memory_bytes'),
                   min_available_bytes=doc.get('min_available_bytes'), attempt_id=doc.get('attempt_id'),
                   result=_bounded(doc.get('result'), limit, _evidence_how(obs_id)),
                   artifacts=_artifact_sizes(host, task_id, artifacts))
        if doc.get('replayed_from'):
            run['replayed_from'] = doc['replayed_from']
        runs.append(run)
    return runs


def _checks(host, task_id, node_id, limit):
    """Capsule sign-offs, the node verdict, and host measurements with readable evidence links."""
    from .node_check import checks_for

    out = []
    for row in checks_for(host, task_id, node_id):
        record_id = row['obs_id']
        verdict = row.get('output') == 'node'
        role = 'node_verdict' if verdict else 'capsule_check' if 'subjects' in row else 'host_measurement'
        details = {k: row[k] for k in ('findings', 'issues', 'agent_reply', 'measurements', 'tool_rows',
                   'subjects', 'candidates', 'signoffs', 'source_artifacts', 'found', 'entry') if k in row}
        out.append(dict(id=record_id, role=role, output=row.get('output'), cc=row.get('cc'),
                        release=row.get('release'), state=row['state'], passed=row['passed'],
                        outcome=row.get('outcome'), reason=row.get('reason'),
                        details=_bounded(details, limit, _evidence_how(record_id))))
    return out


# -- the brief -----------------------------------------------------------------------------------------------

def _task_view(task, contract, contracts):
    record = {k: task[k] for k in ('task_id', 'objective', 'constraints', 'allowed_effects', 'target', 'budget',
                                   'contract_id', 'source', 'resources', 'operator_labels', 'initial_run_config')
              if task.get(k) not in (None, '', {}, [])}
    body = {k: v for k, v in contract.items() if k != 'extensions'}
    extensions = {k: v for k, v in (contract.get('extensions') or {}).items() if k != 'factory.node-contracts'}
    if extensions:
        body['extensions'] = extensions
    return dict(record=record, contract=body, node_contracts=(contracts or {}).get('nodes', []))


def _plan_view(host, task_id, graph, contracts, node_id, prelim):
    from .node_contract import node as contract_node_of
    from .scheduler import effective_contract
    plan = []
    for item in graph['nodes']:
        contract = effective_contract(host, task_id, item, contracts)[0] if item['state'] not in {'cancelled', 'superseded'} else None
        view = {k: item[k] for k in ('node_id', 'kind', 'state', 'depends_on', 'node_contract', 'final_contract', 'hold',
                                     'reason', 'outcome', 'retry_from', 'evidence_ids', 'attempt_ids') if item.get(k)}
        view['objective'] = (contract or {}).get('objective') or item.get('title')
        if item['node_id'] == node_id:
            view['this'] = True
        plan.append(view)

    def neighbour(name):
        contract = contract_node_of(contracts, name) or {}
        return dict(node_contract=name, kind=contract.get('kind'), objective=contract.get('objective'),
                    outputs=[dict(name=o['name'], kind=o['kind'], criteria=o.get('criteria', [])) for o in contract.get('outputs', [])],
                    **({'briefing': contract['briefing']} if contract.get('briefing') else {}))
    neighbours = dict(predecessors=[neighbour(p) for p in prelim.get('predecessors', [])])
    handoff = prelim.get('hands_to')
    if handoff == 'lab_manager':
        staged = (contracts or {}).get('staged_release')
        objective = ('The lab manager seals delivery for the graph measurement node.' if staged else
                     'The lab manager receives the delivered engine and runs the lab arms.')
        neighbours['hands_to'] = dict(node_contract=handoff, objective=objective)
    elif handoff == 'operator':
        neighbours['hands_to'] = dict(node_contract=handoff, objective='The operator receives the release verdict.')
    else:
        neighbours['hands_to'] = neighbour(handoff)
    return dict(rev=graph['rev'], nodes=plan), neighbours


def _upstream(host, task_id, graph, contracts, direct, limits):
    """Every done node: (record bound for this node's direct predecessors, record bound for the others)."""
    from .scheduler import accepted_checks, effective_contract, recorded_finals
    finals = {(r['node_id'], r['digest']): r for r in recorded_finals(host, task_id)}
    out = {}
    for item in graph['nodes']:
        if item['state'] != 'done' or not item.get('final_contract'):
            continue
        final, _ = effective_contract(host, task_id, item, contracts)
        record = finals.get((item['node_id'], item.get('final_contract')))
        limit = limits[0] if item['node_id'] in direct else limits[1]
        out[item['node_id']] = dict(
            node_contract=item.get('node_contract') or item['node_id'], outcome=item.get('outcome'),
            **({'direct_predecessor': True} if item['node_id'] in direct else {}),
            final_contract=item.get('final_contract'), contract=final,
            **({'finalized': dict(rationale=record['rationale'], diff=record['diff'], by=record.get('by'),
                                  cc_versions=record.get('cc_versions'))} if record else {}),
            bound_ccs=[c['cc'] for c in final['ccs']],
            accepted_checks=accepted_checks(host, task_id, item['node_id'], limit=500, detail_chars=limit),
            evidence=[_record(host, task_id, rid, limit) for rid in item.get('evidence_ids', [])],
            capped_runs=capped_runs(host, task_id, item['node_id'], limit))
    return out


def _operator_notes(host, task_id, limit):
    from .operator_notes import directory
    notes = []
    try:
        paths = sorted(directory(host.home, task_id).iterdir())
    except FileNotFoundError:  # no inbox has been created
        return notes
    for path in paths:
        if path.suffix != '.json':
            continue
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or value.get('task_id') != task_id:
                raise ValueError('Expected an operator note for this task')
            if not isinstance(value.get('note_id'), str) or not value['note_id'] or not isinstance(value.get('text'), str) \
                    or not value['text'].strip() or type(value.get('created')) not in (int, float):
                raise ValueError('Expected a note ID, creation time and nonempty text')
            notes.append(dict(note_id=value['note_id'], created=value['created'], node_id=value.get('node_id'),
                              **_cut_text(value['text'], limit, 'The operator inbox holds the whole note.')))
        except (OSError, ValueError) as exc:
            notes.append(dict(file=path.name, error=str(exc)))
    return sorted(notes, key=lambda n: (n.get('created') or 0, n.get('note_id') or ''))


def _host_observations(host, task_id, kinds):
    rows = host._db.execute('SELECT obs_id, kind, "values", host_run FROM observations WHERE task_id=? '
                            f'AND kind IN ({", ".join("?" for _ in kinds)}) ORDER BY rowid', (task_id, *kinds))
    for obs_id, kind, values, host_run in rows:
        if json.loads(host_run):
            yield obs_id, kind, json.loads(values)


def _scheduler_history(host, task_id, node_id, limit):
    from .scheduler import TURN_KIND, TURN_END_KIND
    from .scheduler_actions import CC_REQUEST_KIND, CC_RESOLVED_KIND, END_KIND, FIX_TURN_KIND, REPLAN_KIND, REPLAN_DONE_KIND
    kinds = (TURN_KIND, TURN_END_KIND, CC_REQUEST_KIND, 'cc_request_dispatch', CC_RESOLVED_KIND,
             REPLAN_KIND, REPLAN_DONE_KIND, END_KIND, FIX_TURN_KIND)
    turns, actions, requests = [], [], set()
    for obs_id, kind, values in _host_observations(host, task_id, kinds):
        if kind in ('cc_request_dispatch', CC_RESOLVED_KIND, REPLAN_DONE_KIND):
            if values['request_id'] not in requests:
                continue
        elif values['node_id'] != node_id:
            continue
        if kind in (CC_REQUEST_KIND, REPLAN_KIND):
            requests.add(obs_id)
        if kind == TURN_KIND:
            values = {k: values[k] for k in ('turn_id', 'mode', 'attempt', 'check_id', 'issued', 'deadline') if k in values}
        records = turns if kind in (TURN_KIND, TURN_END_KIND) else actions
        records.append(dict(id=obs_id, kind=kind, values=_bounded(values, limit, _evidence_how(obs_id))))
    return dict(scheduler_turns=turns, scheduler_actions=actions)


def _history(host, task_id, graph, node, limit):
    from .scheduler import FINAL_KIND, REFUSAL_KIND, operator_inputs, _failures
    operator = dict(
        graph_changes=[dict(rev=h['rev'], patch=_bounded(h.get('patch'), limit, ''), created=h.get('created'))
                       for h in graph.get('history', []) if h.get('origin') == 'operator'],
        notes=_operator_notes(host, task_id, limit),
        excused_attempts=[{**v, 'id': o} for o, v, _, _ in _observations(host, task_id, 'attempt_excused')],
        halts=[{**v, 'id': o} for o, v, _, _ in _observations(host, task_id, 'operator_halt')],
        inputs=operator_inputs(host, task_id, text_chars=limit),
        host_readings=[dict(id=o, values=_bounded(v, limit, _evidence_how(o)))
                       for o, v, _, _ in _observations(host, task_id, 'host_reading')][-10:])
    refusals = [dict(id=o, node_id=v['node_id'], by=v.get('by', 'scheduler-agent'), problems=v['problems'],
                     rationale=_cut_text(v.get('rationale'), limit, _evidence_how(o))['text'])
                for o, v, _, _ in _observations(host, task_id, REFUSAL_KIND)]
    contract_name = node.get('node_contract') or node['node_id']
    failures, _ = _failures(host, task_id, graph, contract_name)
    for failure in failures:
        failure['checks'] = _checks(host, task_id, failure['node_id'], limit)
        failure['capped_runs'] = capped_runs(host, task_id, failure['node_id'], limit)
    finals = [dict(id=o, node_id=v['node_id'], digest=v['digest'], by=v.get('by'), rationale=v['rationale'], diff=v['diff'],
                   final=_bounded(v['final'], 4 * limit, _evidence_how(o)), cc_versions=v.get('cc_versions'))
              for o, v, _, _ in _observations(host, task_id, FINAL_KIND) if v['node_contract'] == contract_name]
    this = dict(failures=failures, earlier_finals=finals,
                checks=_checks(host, task_id, node['node_id'], limit),
                traces=_node_traces(host, task_id, node),
                capped_runs=capped_runs(host, task_id, node['node_id'], limit))
    return dict(operator=operator, refusals=refusals, this_node=this,
                **_scheduler_history(host, task_id, node['node_id'], limit))


def _queue(host, task_id):
    rows = host._db.execute('SELECT attempt_id, kind, state, request, started, ended FROM attempts WHERE task_id=? '
                            "AND state IN ('queued', 'running')", (task_id,)).fetchall()
    task_jobs = [dict(attempt_id=a, kind=k, state=s, node_id=json.loads(r or '{}').get('node_id'),
                      recipe=json.loads(r or '{}').get('recipe'), started=st, ended=en) for a, k, s, r, st, en in rows]
    shared, directory = None, os.environ.get('JOBQ_DIR')
    if directory:
        jobs = []
        try:
            for path in Path(directory).glob('job-*.json'):
                j = json.loads(path.read_text(encoding='utf-8'))
                jobs.append({k: j.get(k) for k in ('id', 'state', 'class', 'name', 'submitted', 'started', 'ended')})
            jobs.sort(key=lambda j: (str(j.get('submitted')), str(j.get('id'))))
            active = [j for j in jobs if j.get('state') in ('queued', 'running', 'cancel_requested')]
            shared = dict(active=active[:QUEUE_LIMIT], recent=[j for j in jobs if j not in active][-10:])
        except (OSError, ValueError) as exc:
            shared = dict(unavailable=str(exc)[:300])
    return dict(this_task=task_jobs, **({'shared_jobq': shared} if shared is not None else {}))


def _machine():
    state_file = os.environ.get('FACTORY_MACHINE_STATE')
    if not state_file:
        return None
    try:
        with open(state_file, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        return {'unavailable': str(exc)}


def _run_state(home, task_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
        raise ValueError(f'Invalid controller task ID: {task_id}')
    path = home / 'sessions' / f'{task_id}.state.json'
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f'Cannot read run state {path}: {exc}') from exc
    # Standalone scheduler turns persist their retry counters before a controller run has started.
    if isinstance(state, dict) and ('finalize_tries' in state or 'revise_tries' in state) and \
            state.keys().isdisjoint(('started', 'turns', 'active_s', 'tick')):
        return None
    if not isinstance(state, dict) or type(state.get('turns')) is not int or state['turns'] < 0:
        raise ValueError(f'Run state {path} requires a nonnegative turn count')
    return state


def _active_seconds(state, now):
    """Controller time accounting at a single instant, including checkpoints predating active_s."""
    if 'active_s' in state:
        elapsed = state['active_s']
        if state.get('tick') is not None:
            elapsed += now - state['tick']
        return elapsed
    if 'started' not in state:
        raise ValueError('Run state has neither accumulated active seconds nor a start time')
    return max(0, now - state['started']) if state['started'] is not None else 0


def _remaining_budget(budget, turns, elapsed):
    if 'max_turns' not in budget or 'wall_clock_s' not in budget:
        raise ValueError('Run budget requires max_turns and wall_clock_s')
    return dict(turns=max(0, budget['max_turns'] - turns),
                wall_clock_s=max(0, budget['wall_clock_s'] - elapsed))


def _run_budget(host, task):
    task_id = task['task_id']
    state = _run_state(host.home, task_id)
    if state is None:
        return 'no run yet'
    now = time.time()
    from .run_pause import unworked_turns
    charged = state['turns'] - len(unworked_turns(host, task_id))
    left = _remaining_budget(task['budget'], charged, _active_seconds(state, now))
    owner_id = task['constraints'].get('campaign_budget_owner')
    if owner_id:
        owner = host.get_task(owner_id)
        turns = charged
        for other_id, constraints in host._db.execute('SELECT task_id, constraints FROM tasks WHERE task_id != ?',
                                                       (task_id,)):
            if other_id == owner_id or json.loads(constraints).get('campaign_budget_owner') == owner_id:
                other = _run_state(host.home, other_id)
                if other is not None:
                    turns += other['turns'] - len(unworked_turns(host, other_id))
        campaign = _remaining_budget(owner['budget'], turns, now - owner['created'])
        left = {key: min(left[key], campaign[key]) for key in left}
    return left


def _bound_in_run(host, task_id, graph, contracts, node_id):
    """Capsule id -> earlier nodes of this task that bound it, with how they ended."""
    from .scheduler import effective_contract
    used = {}
    for item in graph['nodes']:
        if item['node_id'] == node_id or not item.get('final_contract') or item['state'] in {'cancelled', 'superseded'}:
            continue
        contract, needs_final = effective_contract(host, task_id, item, contracts)
        if needs_final or not contract:
            continue
        for cc in (entry['cc'] for entry in contract['ccs']):
            used.setdefault(cc, []).append(dict(
                node_id=item['node_id'], node_contract=item.get('node_contract') or item['node_id'], state=item['state'],
                **({'outcome': item['outcome']} if item.get('outcome') else {}),
                **({'reason': item['reason']} if item.get('reason') else {})))
    return used


def _decision_history(host, task_id, graph):
    """Per-node capsule release histories and node verdict histories, including failed generations."""
    from .final_binding import BINDING_KIND
    from .node_check import checks_for
    from .scheduler import recorded_finals

    bindings = {values['digest']: values['releases']
                for _, _, values in _host_observations(host, task_id, (BINDING_KIND,))}
    finals = recorded_finals(host, task_id)
    capsule_history, verdict_history = {}, {}
    for node in graph['nodes']:
        key = node['node_id']
        counts = capsule_history[key] = {}
        verdicts = verdict_history[key] = dict(pass_count=0, fail_count=0, error_count=0, records=[])
        for final in (f for f in finals if f['node_id'] == key):
            for entry in final['final']['ccs']:
                cc = entry['cc']
                counts.setdefault(cc, dict(pass_count=0, fail_count=0, error_count=0, releases=[]))
                release = final.get('cc_releases', {}).get(cc)
                version = final.get('cc_versions', {}).get(cc)
                release_row = dict(release=release, version=version)
                if release_row not in counts[cc]['releases']:
                    counts[cc]['releases'].append(release_row)
        for row in checks_for(host, task_id, key):
            if 'subjects' not in row or row['state'] != 'finished':
                continue
            count = row['outcome'] + '_count'
            if row['output'] == 'node':
                verdicts[count] = verdicts.get(count, 0) + 1
                verdicts['records'].append(dict(id=row['obs_id'], verdict=row['outcome'],
                                                reason=row.get('reason'),
                                                issues=_bounded(row.get('issues', []), 1500, _evidence_how(row['obs_id']))))
                continue
            cc = row['output'].removeprefix('cc:')
            pin = bindings.get(row['binding'], {}).get(cc, {})
            summary = counts.setdefault(cc, dict(pass_count=0, fail_count=0, error_count=0, releases=[]))
            # A newer review can supersede an in-flight capsule check.
            summary[count] = summary.get(count, 0) + 1
            release = dict(release=row.get('release') or pin.get('release'), version=pin.get('version'))
            if release not in summary['releases']:
                summary['releases'].append(release)
            summary['latest'] = dict(id=row['obs_id'], verdict=row['outcome'], **release,
                                     findings=_bounded(row.get('findings', []), 2000, _evidence_how(row['obs_id'])))
    return capsule_history, verdict_history


def _registration_scope(host, task_id, pin):
    from jiuwenswarm.ccv2.ccv2 import Host
    from .cc_selection import KIND, PROVENANCE
    qualification_task = pin.get('origin_task', task_id)
    record = host.read(qualification_task, pin['registration'])
    values = record['values']
    if (record.get('kind') != KIND or record.get('host_run') != PROVENANCE
            or any(values.get(k) != pin.get(k) for k in ('cc', 'version', 'release', 'capabilities'))):
        raise ValueError('Capsule binding differs from the trusted registration')
    proof = values['qualification']
    scope = {key: proof[key] for key in ('claim_scope', 'runtime_qualified', 'scientific_benefit',
                                        'verification_ids') if key in proof}
    runner = Host.verified_manifest(host.home / 'ccstore', pin['release']).get('native_runner')
    if runner:
        scope['native_runner'] = runner
    from .cc_factory import LEGACY_POLICY, POLICY, actor_kit_transfer_evidence
    from .store import NotFound
    if proof.get('policy_id') in (LEGACY_POLICY, POLICY) and len(proof.get('verification_ids', [])) == 1:
        try:
            scope['actor_kit_transfer'] = actor_kit_transfer_evidence(
                host, qualification_task, proof['verification_ids'][0], pin['release'])
        except (ValueError, OSError, KeyError, NotFound):
            scope['actor_kit_transfer_unavailable'] = True
    return scope


def _roster_known(known, eligible, used, planner_advice):
    """CC-06: Prune advisory catalog exposure to the active MiMo roster plus explicitly eligible/used CCs."""
    if not planner_advice:
        return known
    from . import cc_roster
    keep = set(eligible or ()) | set(used or ()) | {cc for cc, entry in known.items() if entry.get('origin_task')}
    filtered = cc_roster.filter_catalog(known, profile='mimo_spark')
    for cc_id in keep:
        if cc_id in known and cc_id not in filtered:
            filtered[cc_id] = known[cc_id]
    return filtered


def _capsules(known, eligible, used, file_chars, node=None, summaries=None, *, advisory=False, detail=None):
    out = {}
    summaries = {} if summaries is None else summaries
    for cc, entry in known.items():
        outside_shortlist = bool(eligible and cc not in eligible)
        if outside_shortlist and not advisory:
            continue
        summary = (outside_shortlist and cc not in used) or (detail is not None and cc not in detail)
        if summary and cc in summaries:
            out[cc] = summaries[cc]
            continue
        try:
            item = capsule_view(cc, entry, file_chars, node=node, summary=summary)
        except Exception as exc:  # noqa: BLE001 - a broken capsule folder must not stop the brief
            item = dict(entry, unavailable=str(exc)[:300],
                        reading=f'Read the capsule with factory.scheduler.capsule {{"id": "{cc}"}}.')
        if summary:
            summaries[cc] = item
        else:
            item['used_in_this_run'] = used.get(cc, [])
        out[cc] = item
    return out


def _model_capsules(known, eligible, node, advisory, detail):
    result = {}
    for cc_id, row in known.items():
        if eligible and cc_id not in eligible and not advisory:
            continue
        summary = {'purpose': row.get('purpose', '')[:72]}
        if cc_id in detail:
            try:
                view = capsule_view(cc_id, row, 0, node=node, summary=True)
            except (OSError, ValueError, KeyError):
                view = row
            for key in ('capabilities', 'checker_tools_by_output', 'checker_binding_unavailable'):
                if key in view:
                    summary[key] = view[key]
        result[cc_id] = summary
    return result


def _node_traces(host, task_id, node):
    from .node_check import _attempt_traces, checks_for

    finals = [(obs_id, values, created) for obs_id, values, _, created in _observations(host, task_id, 'node_contract_final')
              if values['node_id'] == node['node_id'] and values['digest'] == node.get('final_contract')]
    if not finals:
        return {}
    obs_id, _, since = finals[-1]
    claims = {c['output'].removeprefix('cc:'): c.get('step_claim')
              for c in checks_for(host, task_id, node['node_id'])
              if c.get('generation', {}).get('final') == node['final_contract'] and c['output'].startswith('cc:')}
    return _bounded(_attempt_traces(host, task_id, node, since, claims), 4 * RECORD_CHARS,
                    'Read the node verdict packet artifact for its verifier inputs. ' + _evidence_how(obs_id))


def _failure_view(host, task_id, node, contracts):
    """For a revise turn: the current final (start the revision from it) and everything about the failure."""
    from .run_manager import actions as manager_actions
    from .scheduler import effective_contract
    from .scheduler_actions import attempts_used, latest_failure, max_attempts, revisions
    current, needs_final = effective_contract(host, task_id, node, contracts)
    if needs_final:
        raise ValueError(f'Cannot read the current final {node["final_contract"]} for node {node["node_id"]}')
    failed = latest_failure(host, task_id, node)
    conflict = merge_conflict_view(host, task_id, node) if failed is None else None
    node_id = node['node_id']
    rows = host._db.execute('SELECT attempt_id, kind, state, request, started, ended, result_refs FROM attempts '
                            'WHERE task_id=?', (task_id,))
    attempts = [dict(attempt_id=a, kind=k, state=s, started=st, ended=en, result_refs=json.loads(refs or '[]')[:12])
                for a, k, s, r, st, en, refs in rows if json.loads(r or '{}').get('node_id') == node_id]
    # A measurement can arrive after the verifier and after the original job result was sealed.
    # Point the repair session to that evidence without modifying the old verdict or result.
    if failed:
        additions = host._db.execute("""
            SELECT a.producer_attempt, a.artifact_id FROM artifacts a
            JOIN attempts j ON j.task_id=a.task_id AND j.attempt_id=a.producer_attempt
            JOIN observations v ON v.task_id=a.task_id AND v.obs_id=?
            WHERE a.task_id=? AND json_extract(j.request, '$.node_id')=? AND a.created>v.created
            ORDER BY a.created DESC, a.artifact_id LIMIT 12
        """, (failed['obs_id'], task_id, node_id))
        indexed = {attempt['attempt_id']: attempt for attempt in attempts}
        for producer, artifact_id in additions:
            indexed[producer].setdefault('evidence_since_check', []).append(artifact_id)
    return dict(current_final=current, draft_final=current, failure=dict(
        failed_check=failed['obs_id'] if failed else None,
        issues=(failed or {}).get('issues', []),
        capsule_findings=(failed or {}).get('repair', {}).get('findings', (failed or {}).get('findings', [])),
        reason=(failed or {}).get('reason'),
        decision=_bounded((failed or {}).get('agent_reply'), RECORD_CHARS, _evidence_how((failed or {}).get('obs_id', ''))),
        check=_record(host, task_id, failed['obs_id'], RECORD_CHARS) if failed else None,
        evidence=[_record(host, task_id, aid, RECORD_CHARS) for aid in (failed or {}).get('source_artifacts', [])[:12]],
        checks=_checks(host, task_id, node_id, RECORD_CHARS),
        revisions=[{k: r.get(k) for k in ('revision', 'previous_digest', 'digest', 'failed_check', 'reason', 'worker_brief',
                                          'obs_id')} for r in revisions(host, task_id, node_id)],
        attempts_used=attempts_used(host, task_id, node_id), max_attempts=max_attempts(host.get_task(task_id)),
        attempts=attempts, traces=_node_traces(host, task_id, node),
        capped_runs=capped_runs(host, task_id, node_id, RECORD_CHARS),
        fix_notes=[{k: a.get(k) for k in ('type', 'text', 'evidence_ids', 'checkpoint', 'obs_id')}
                   for a in manager_actions(host, task_id) if a.get('node_id') == node_id],
        actions=('scheduler.revise: revision n+1 of the final with a worker_brief; scheduler.cc_request: a capsule '
                 'fix, revision or new capsule; scheduler.replan: adjust the plan; scheduler.end_run: end execution with evidence'
                 + ('; scheduler.reopen {node_id, predecessor, rationale, worker_brief}: reopen one done predecessor '
                    'named in the merge conflict with a brief for its worker (a revised final of this join instead '
                    'runs it with the diffs that apply and hands it the conflicting ones)' if conflict else '')
                 + '. Retain every prior criterion and every required capsule check. Explain in the worker brief '
                   'how the available evidence satisfies the affected criteria.'),
        **({'merge_conflict': conflict} if conflict else {})))


def merge_conflict_view(host, task_id, node):
    """The node's open merge conflict (parallel execution with worktrees): which predecessor diffs applied, which
    one failed and why, which were not tried, and the reopens made for it so far; None without one."""
    from .parallel import open_conflict
    from .scheduler_actions import merge_reopens
    conflict = open_conflict(host, task_id, node['node_id'], node)
    if conflict is None:
        return None
    return dict(record=conflict['obs_id'], base=conflict.get('base'), applied=conflict.get('applied'),
                failed=_bounded(conflict.get('failed'), RECORD_CHARS, _evidence_how(conflict['obs_id'])),
                remaining=conflict.get('remaining'),
                reopens=[{k: r.get(k) for k in ('predecessor', 'reason', 'worker_brief', 'attempt', 'obs_id')}
                         for r in merge_reopens(host, task_id, node['node_id'])])


def finalize_brief(store, task_id, node_id, *, model_packet=False):
    from .contract import load_for_task
    from .node_finalize import draft_final
    from .scheduler import ContractUnavailable, _contracts, _graph, _resolve, catalog, preliminary_for, remaining_limits
    host = getattr(store, '_store', store)
    if hasattr(store, '_check'):
        store._check(task_id)
    task = host.get_task(task_id)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown plan node: ' + node_id)
    contracts = _contracts(host, task)
    prelim = preliminary_for(task, node, contracts)
    try:
        contract = load_for_task(task, task['contract_id']) if task.get('contract_id') else {}
    except (OSError, ValueError) as exc:
        raise ContractUnavailable(f'Cannot read task contract {task["contract_id"]} for the scheduler brief: {exc}') from exc
    plan, neighbours = _plan_view(host, task_id, graph, contracts, node_id, prelim)
    known = catalog(store=host, task_id=task_id)
    from . import cc_performance, plan_catalog
    performance = cc_performance.context(host, task_id, contract)
    if performance:
        from .profile_gaps import task_releases

        installed = plan_catalog.load(ccs_root(), include_builtin=False, qualified=task_releases(host, task_id))
        declared = cc_performance.declarations(installed['capsules'])
        known = {cc: dict(entry, **({'performance_scope': declared[cc]} if cc in declared else {}))
                 for cc, entry in known.items()}
    from .scheduler import planner_binding_advice, selected_catalog
    for cc, pin in selected_catalog(host, task_id, node_id).items():
        purpose = ('Fixture-qualified actor operations offered for this task' if pin.get('origin_task')
                   else 'Request-qualified actor operations for this node')
        known[cc] = dict(pin, purpose=purpose,
                         capability_roles={name: 'actor' for name in pin['capabilities']},
                         qualification_scope=_registration_scope(host, task_id, pin))
    planner_advice = planner_binding_advice(host, task, prelim)
    eligible = (prelim.get('work') or {}).get('eligible_ccs')
    used = _bound_in_run(host, task_id, graph, contracts, node_id)
    detail = None
    budget = BRIEF_CHARS
    levels = LEVELS
    model_capsules = None
    if model_packet:
        budget = min(MODEL_BRIEF_BYTES, 7_800) if planner_advice else MODEL_BRIEF_BYTES
        work = prelim.get('work') or {}
        primary = [row['cc'] for row in prelim.get('ccs', [])]
        detail = {*primary, *used, *(work.get('helpful_ccs') or [])}
        levels = ((0, 600, 200),)
    capsules, verdicts = _decision_history(host, task_id, graph)
    fixed = dict(schema='factory.finalize-brief/2', task_id=task_id, node_id=node_id, state=node['state'],
                 task=_task_view(task, contract, contracts), plan=plan, neighbours=neighbours,
                 briefing=prelim.get('briefing'), preliminary=prelim, draft_final=draft_final(prelim),
                 inputs=_resolve(host, task, prelim, graph['nodes'], node),
                 latest_operator_note=None, budget_left=_run_budget(host, task), capsule_history=capsules, node_verdict_history=verdicts,
                 **({'planner_binding_advice': True} if planner_advice else {}))
    if model_packet:
        notes = _operator_notes(host, task_id, 1200)
        current_note = next((note for scope in (node_id, None) for note in reversed(notes)
                             if note.get('text') and note.get('node_id') == scope), None)
        if current_note:
            fixed['latest_operator_note'] = current_note
    if performance:
        fixed['performance_context'] = performance
    from itertools import islice
    from .profile_gaps import available_nominations, controls
    if gap_controls := controls(task):
        gaps = list(islice(available_nominations(host, task_id, gap_controls), 4))
        if gaps:
            fixed['profile_gap_requests'] = [row['request'] for row in gaps]
    from .rsi_cc_requests import pending
    proposals = pending(host, task_id, node_id)
    if proposals:
        fixed['rsi_cc_proposals'] = dict(
            proposals=proposals,
            action='Review the cited finding. When a proposal is needed for this node, submit its request '
                   'with factory.scheduler.cc_request during the authorized Scheduler turn.')
    if node.get('final_contract'):
        fixed.update(_failure_view(host, task_id, node, contracts))
    limits = fixed['draft_final'].get('node_limits', {})
    fixed['limits_left'] = remaining_limits(host, task_id, node_id, limits)
    from .scheduler_actions import worker_brief_for
    reopened = worker_brief_for(host, task_id, node)
    if reopened and reopened.get('merge_conflict'):  # reopened for a merge conflict at a join: what to change
        fixed['merge_reopen'] = reopened
    if (contracts or {}).get('staged_release'):
        from .node_check import VERIFIER_GRANTS
        fixed['host_verifier'] = dict(
            access=VERIFIER_GRANTS,
            invocation='The worker calls factory.node_check.start with process.exec; the host runs the contracted '
                       'verifier under these independent grants. Preserve the worker authority ceiling.')
    direct = set(node.get('depends_on', []))
    checker_node = fixed.get('current_final', prelim)
    capsule_summaries = {}
    if model_packet:
        roster = _roster_known(known, eligible, used, planner_advice)
        model_capsules = _model_capsules(roster, eligible, checker_node, planner_advice, detail)
    for level, (file_chars, record_chars, other_chars) in enumerate(levels):
        history = _history(host, task_id, graph, node, record_chars)
        brief = dict(
            fixed, upstream=_upstream(host, task_id, graph, contracts, direct, (record_chars, other_chars)),
            history=history, machine=dict(state=_machine(), queue=_queue(host, task_id)),
            capsules=model_capsules if model_packet else _capsules(known, eligible, used, file_chars,
                               node=checker_node, advisory=planner_advice, detail=detail,
                               summaries=capsule_summaries),
            bounds=dict(file_chars=file_chars, record_chars=record_chars, other_node_record_chars=other_chars,
                        brief_chars=budget,
                        **({'trimmed': f'Bounds tightened {level} step(s) to keep the brief under {budget} '
                                       'characters; cut items say how to read them whole.'} if level else {})),
            reading='factory.scheduler.capsule {"id", "path"?, "offset"?} reads any capsule file; '
                    'factory.scheduler.evidence {"id", "offset"?} reads any record of this task in full.',
            rule='The final contract may be more concrete or stricter than the preliminary one, never weaker. '
                 'Fill every slot, keep every criterion word for word, keep limits at or under the ceiling, '
                 'bind capsules in ccs, and keep the single node verifier. For checker.tools, select an eligible row '
                 'from the capsule\'s checker_tools_by_output for the actual output. Each row has tool (fully qualified '
                 'capsule ID and capability) and outputs (the output names it checks). Use checker.tools: [] for '
                 'agent-only sign-off where the contract permits it. Preserve required tool rows and their stage, seal, '
                 'and input pins. Use the task and capsule materials to establish the stage of any new checker row. '
                 'If the preliminary contract cannot be met as written, report it as a spec gap.'
                 + (' The native planner capsule shortlist is advice. The catalog includes other binding choices.'
                    if planner_advice else ''),
            # Kept at the top level as in brief 1: refusals of this node, earlier finals and failures of this node
            # contract, operator inputs, constraints and resources.
            refusals=[dict(problems=r['problems'], rationale=r['rationale'], by=r['by'])
                      for r in history['refusals'] if r['node_id'] == node_id],
            failures=history['this_node']['failures'],
            earlier_finals=[{k: f[k] for k in ('node_id', 'digest', 'diff', 'rationale')}
                            for f in history['this_node']['earlier_finals']],
            operator_inputs=history['operator']['inputs'],
            constraints=task.get('constraints'), resources=task.get('resources') or {})
        if _size(brief) <= budget:
            break
    if _size(brief) > budget:
        brief = _fit(brief, budget, keep_capsules=model_packet)
    return brief


# -- paging --------------------------------------------------------------------------------------------------

# Lists paged oldest first (each keeps its newest half per step), in the order they give way.
PAGED_LISTS = (('history', 'operator', 'host_readings'), ('history', 'operator', 'graph_changes'),
               ('history', 'operator', 'notes'), ('history', 'operator', 'halts'),
               ('history', 'operator', 'excused_attempts'), ('history', 'refusals'),
               ('history', 'this_node', 'capped_runs'), ('history', 'this_node', 'checks'),
               ('history', 'this_node', 'failures'), ('history', 'this_node', 'earlier_finals'),
               ('history', 'scheduler_turns'), ('history', 'scheduler_actions'),
               ('refusals',), ('failures',), ('earlier_finals',),
               ('failure', 'checks'), ('failure', 'attempts'), ('failure', 'capped_runs'),
               ('failure', 'revisions'), ('failure', 'fix_notes'))
# Kept whatever the budget: what the node is and the identities of what it takes.
CORE = ('schema', 'task_id', 'node_id', 'state', 'preliminary', 'draft_final', 'inputs', 'limits_left', 'budget_left',
        'latest_operator_note', 'bounds', 'reading', 'rule')
REVISE_CORE = ('failure', 'current_final', 'draft_final', 'briefing')


def _at(brief, path):
    value = brief
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _ids(items):
    return [str(i.get('id') or i.get('obs_id') or i.get('attempt_id') or i.get('node_id') or i.get('rev') or '')
            for i in items if isinstance(i, dict)][:20]


def _upstream_ids(upstream):
    out = {}
    for key, item in upstream.items():
        kept = {f: item.get(f) for f in ('node_contract', 'outcome', 'final_contract', 'direct_predecessor')
                if item.get(f) is not None}
        checks = item.get('accepted_checks') or {}
        kept['accepted_checks'] = sorted(str(c.get('check')) for c in checks.values() if isinstance(c, dict))
        out[key] = kept
    return out


def _neighbour_ids(neighbours):
    out = {}
    for key, value in neighbours.items():
        if isinstance(value, list):
            out[key] = [{f: n.get(f) for f in ('node_contract', 'kind', 'objective')} for n in value]
        elif isinstance(value, dict):
            out[key] = {f: value.get(f) for f in ('node_contract', 'objective')}
    return out


REDUCERS = (
    ('upstream', _upstream_ids),
    ('capsules', lambda v: {k: {f: c[f] for f in (
        'version', 'folder', 'purpose', 'capabilities', 'capability_roles', 'role_evidence_gap', 'qualification_scope',
        'performance_scope', 'release', 'registration', 'used_in_this_run', 'checker_tools_by_output',
        'checker_binding_unavailable') if f in c}
                            for k, c in v.items()}),
    ('performance_context', lambda v: {k: v[k] for k in ('primary_kpi', 'target', 'workload', 'status')
                                     if k in v} | {'report_ids': [r['id'] for r in v.get('reports', [])]}),
    ('operator_inputs', lambda v: {k: {f: i.get(f) for f in ('path', 'sha256', 'artifact_id') if f in i}
                                   for k, i in v.items()}),
    ('history', lambda v: dict(operator=dict(inputs=sorted((v.get('operator') or {}).get('inputs') or {})),
                               refusals=_ids(v.get('refusals') or []))),
    ('neighbours', _neighbour_ids),
    ('task', lambda v: dict(record={k: (v.get('record') or {}).get(k) for k in ('task_id', 'objective', 'contract_id')},
                            node_contracts=[n.get('node_id') for n in v.get('node_contracts') or []])),
    ('plan', lambda v: dict(rev=v.get('rev'), nodes=[{k: n.get(k) for k in ('node_id', 'state', 'depends_on',
                                                                             'node_contract', 'this') if n.get(k)}
                                                     for n in v.get('nodes') or []])),
    ('constraints', lambda v: sorted(v) if isinstance(v, dict) else v),
    ('resources', lambda v: sorted(v) if isinstance(v, dict) else v),
    ('briefing', lambda v: {'summary': v.get('summary')} if isinstance(v, dict) else v),
)


def _fit(brief, budget, *, keep_capsules=False):
    """Page the brief down to ``budget`` bytes: history lists oldest first, then upstream, capsule, task and plan
    detail, keeping record ids and how to read them. The core (CORE) is never dropped."""
    import copy
    brief = copy.deepcopy(brief)
    protected = CORE + REVISE_CORE if 'failure' in brief else CORE
    paged = []
    brief['bounds'] = dict(brief.get('bounds') or {}, paged=paged, paging=(
        f'The brief was over {budget} bytes; the parts listed in paged were cut or reduced to ids. '
        'factory.scheduler.evidence reads any record of this task; factory.scheduler.capsule reads any capsule.'))

    def fits():
        return _size(brief) <= budget
    for path in PAGED_LISTS:
        items = _at(brief, path)
        if not isinstance(items, list) or not items:
            continue
        total, entry = len(items), None
        minimum = 1 if path[0] == 'failure' else 0
        while len(items) > minimum and not fits():
            keep = max(minimum, len(items) // 2)
            dropped = items[:len(items) - keep]
            del items[:len(items) - keep]
            if entry is None:
                entry = dict(at='.'.join(path), of=total, kept=len(items), omitted_ids=_ids(dropped))
                paged.append(entry)
            else:
                entry.update(kept=len(items), omitted_ids=(entry['omitted_ids'] + _ids(dropped))[:20])
        if fits():
            return brief
    for key, reduce in REDUCERS:
        if key not in protected and brief.get(key) not in (None, {}, []):
            brief[key] = reduce(brief[key])
            paged.append(dict(at=key, reduced_to='ids'))
            if fits():
                return brief
    if keep_capsules:
        brief['capsules'] = {cc_id: {'purpose': row.get('purpose', '')[:48]}
                             for cc_id, row in brief['capsules'].items()}
        paged.append(dict(at='capsules', reduced_to='purpose'))
        protected += ('capsules',)
        if fits():
            return brief
    for key in [k for k in brief if k not in protected]:
        brief.pop(key)
        paged.append(dict(at=key, dropped=True))
        if fits():
            return brief
    brief['bounds']['over_budget'] = f'Required scheduler context and paging details exceed the {budget}-byte budget.'
    return brief
