"""Node checks: the host verifies every output of a task graph node before the node can be done.

A node's ``check`` lists its outputs, one verifier each, like M1's one verifier subnode
per output. Nodes planned from node contracts get it from their contract
(``node_contract.check_spec``); a hand-written node can carry the short form
``{verifier, stage, review}``, which means one ``diff`` output named ``change``; a task
can set one per node kind in ``constraints.node_checks``.

The done rule: a checked node closes only by citing, for every required output, the
decisive ``node_check`` observation of that output, and that check must have passed with
the same settings. Only the host writes those observations.

* **The current request decides.** Every check request gets a per-output sequence number
  (a host ``node_check_request`` record, assigned atomically). Only the result of the
  latest request counts; an older request that finishes late, or a check requested before
  an operator reopen, stays in the history and decides nothing.
* **Preliminary contracts need their admitted final.** A node planned from a preliminary
  node contract is checked, set running and closed only under the current admitted final
  (``final_binding.require_final``), with the checks derived from that exact final, and only
  while the identities frozen at dispatch (``final_binding``: dependencies' accepted outputs,
  inputs, capsule content) are unchanged. Legacy contracts run as written.
* **Closure binds the candidate that passed.** A checked working checkout must still hold
  the checked commit and changes when the node closes; a supplied patch is checked only by
  a verifier that reads the patch; an image must come from a build this node submitted.
* **Every obligation has a mandatory decider.** Output criteria need a capsule verifier, a
  blocking review or a host check; ``evidence_obligations`` map to verifier rows
  (``mandatory_checks``: no skipped row at or below the stage claimed), a recorded verifier
  call (``invocation_observation``) and a blocking review (``semantic_assessment``). An
  advisory review stays advice.
* **Verifier inputs.** The contract owns policy inputs (pinned values); a worker may supply
  only the verifier's required subject ports, and for evidence each such value must be one
  of the cited records. The effective input digest is recorded on the check.
* **A failure is not an error.** A check that could not run (reviewer timeout, verifier
  crash) records ``outcome: error`` and is never reused; the same bytes are checked again.

How each output kind is checked, cheapest first:

* ``diff``: the capsule's own ``verify`` capability on the exact change (sealed release,
  digests recomputed), up to a required stage; then, if asked, an **independent
  reviewer**. The reviewer reads a packet with only the node's objective and criteria,
  the capsule's method materials, the verifier's checks and the diff. It runs in its own
  process and session, in an empty directory, with no factory environment, so the agent
  that made a change never approves it. A blocker finding fails the check. Review runs
  only after the verifier passes. ``review: "advisory"`` runs the same reviewer and records its
  verdict and findings on the check (``review.advisory: true``), but only the capsule verifier
  and the host checks decide pass or fail; a reviewer that is missing or errors out does not
  block it either. A reviewer needs no capsule: the node's criteria are
  enough, and the capsule's method makes it sharper when there is one.
* ``source_bundle``: each named lab source bundle is stored, readable and intact.
* ``image``: a successful build attempt of this task whose receipt names the image.
* ``lab_request``: a request sent through the lab manager from this node, whose lab task
  covers the node's arms, checks and metrics.
* ``evidence``: the cited records exist in this task (for a contracted node judged by the
  host alone, each is linked to this node). An evidence reviewer reads an allowlisted view of
  the records (no decision narrative, no text previews), and a blocking reviewer that saw
  only part of its subject cannot pass it.

Diff checks run in the background (a reviewer can take minutes) and are cached by the
exact work, settings and reviewer. Host checks run at once. Expensive evidence (real-model
parity, speed) belongs to the lab, after the deliver node.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml

from .node_contract import STAGES, verifier_stage_problem
from .store import NotFound

KIND = 'node_check'
FORMAT = 'factory.node-check/3'
SHORT_FIELDS = {'verifier', 'stage', 'review'}
OUTPUT_FIELDS = {'name', 'kind', 'required', 'verifier', 'stage', 'review', 'criteria', 'inputs', 'seal'}
OUTPUT_KINDS = ('diff', 'source_bundle', 'image', 'lab_request', 'evidence', 'release')
VERIFIER_GRANTS = ['workspace.read', 'process.exec']
MAX_DIFF = int(os.environ.get('FACTORY_REVIEW_MAX_DIFF', 120_000))
MAX_MATERIAL = 24_000
REQUEST_KIND = 'node_check_request'  # host record: one per check request, numbering the requests of one output
# Record fields an independent reviewer never reads: the builder's reasoning, narrative and session text.
NARRATIVE_KEYS = frozenset({'hypothesis', 'reasoning', 'rationale', 'reason_for_change', 'uncertainty', 'thoughts',
                            'thinking', 'narrative', 'notes', 'note', 'explanation', 'analysis', 'text', 'transcript',
                            'messages', 'message', 'session', 'preview', 'text_preview', 'comment', 'comments',
                            'justification', 'why', 'plan', 'stop_condition', 'expected_evidence', 'limitations'})
# Observation kinds only the host writes (store.ScopedStore refuses them from agents): their values are evidence.
HOST_KINDS = frozenset({'build_result', 'lab_result', 'evaluation', 'admission', 'lab_request', 'lab_report', 'lab_answer',
                        'node_check', 'node_contract_final', 'prior_artifact', 'host_reading', 'capped_run',
                        'operator_input'})
# Stages that need target hardware or a full model. The factory runs its graph without either (it may run off the
# Spark), so no node check inside the graph runs such a verifier: that evidence comes back through the lab manager
# after delivery and is judged by the staged release (runtime_stage consumes the lab manager's validated report).
LAB_STAGES = frozenset({'hardware measurement'})
OBLIGATIONS = ('captured_input_and_output', 'invocation_observation', 'mandatory_checks', 'semantic_assessment')
# Capsule verifiers that run inside a host-owned capped scope once an operator approves them (module: approved, submit).
HOST_SCOPED_VERIFIERS = {'weights.build_expert_scale_wiring': 'jiuwenswarm.factory.wiring_fixture'}
REVIEW_MATERIALS = ('method', 'validation', 'guide')
SEVERITIES = ('blocker', 'major', 'minor')
ADVISORY = 'advisory'  # review: "advisory": recorded and shown, never decides the check
REVIEW_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['verdict', 'summary', 'findings'],
    'properties': {
        'verdict': {'enum': ['pass', 'fail']},
        'summary': {'type': 'string'},
        'findings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['severity', 'file', 'line', 'problem'],
            'properties': {'severity': {'enum': list(SEVERITIES)}, 'file': {'type': 'string'},
                           'line': {'type': ['integer', 'null']}, 'problem': {'type': 'string'}}}}}}


class CheckError(ValueError):
    pass


class ExecutionError(CheckError):
    """The check could not run (reviewer or verifier infrastructure); retryable, never a verdict."""


def _sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else json.dumps(data, sort_keys=True).encode()).hexdigest()


# ---- the check spec and the done rule ---------------------------------------------------
def _capability(value):
    return isinstance(value, str) and value.count('.') >= 2 and all(value.split('.'))


def _check_output(entry):
    if not isinstance(entry, dict) or set(entry) - OUTPUT_FIELDS or not isinstance(entry.get('name'), str) or not entry['name']:
        raise ValueError(f'A check output has fields {sorted(OUTPUT_FIELDS)} and a name')
    if entry.get('kind') not in OUTPUT_KINDS:
        raise ValueError(f'Check output {entry["name"]}: kind is one of {", ".join(OUTPUT_KINDS)}')
    if entry.get('verifier') is not None and not _capability(entry['verifier']):
        raise ValueError('A check verifier is a capsule capability such as engine.build_x.verify')
    problem = verifier_stage_problem(entry)
    if problem:
        raise ValueError(f'Check output {entry["name"]}: {problem}')
    if 'required' in entry and type(entry['required']) is not bool:
        raise ValueError('Check required must be true or false')
    if 'review' in entry and type(entry['review']) is not bool and entry['review'] != ADVISORY:
        raise ValueError(f'Check review must be true, false or "{ADVISORY}"')
    if entry['kind'] == 'diff' and not entry.get('verifier') and entry.get('review') is not True:
        raise ValueError(f'Check output {entry["name"]}: a diff needs a capsule verifier, a blocking review or both '
                         '(an advisory review decides nothing)')
    if entry['kind'] not in ('diff', 'evidence') and entry.get('verifier'):
        raise ValueError(f'Check output {entry["name"]}: capsule verifiers check diff and evidence outputs')
    if entry.get('review') and entry['kind'] not in ('diff', 'evidence'):
        raise ValueError(f'Check output {entry["name"]}: reviews read diffs and evidence; '
                         f'{entry["kind"]} outputs are checked by the host')
    if 'seal' in entry and (entry['kind'] != 'evidence' or not entry.get('verifier') or
                            not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', str(entry['seal']))):
        raise ValueError('Sealing needs a named output of an evidence verifier')
    if 'inputs' in entry and (not isinstance(entry['inputs'], dict) or not entry['inputs'] or not entry.get('verifier')
                              or set(entry['inputs']) & {'checkout', 'diff_path'}):
        raise ValueError(f'Check output {entry["name"]}: pinned inputs are a nonempty object for its verifier '
                         '(checkout and diff_path are set by the host)')
    if 'criteria' in entry and (not isinstance(entry['criteria'], list) or not all(isinstance(c, str) and c for c in entry['criteria'])):
        raise ValueError('Check criteria are a list of sentences')


def pin_inputs(entry, given):
    """The verifier inputs used: the agent's, with the contract's pinned values (targets, tolerances,
    expected ranges) on top. An agent value that differs from a pinned one is refused, so the
    worker cannot loosen its own gate."""
    pinned = entry.get('inputs') or {}
    merged = dict(given or {})
    loosened = sorted(k for k in pinned if k in merged and merged[k] != pinned[k])
    if loosened:
        raise CheckError(f'Output {entry["name"]}: the contract pins verifier inputs {", ".join(loosened)}; '
                         'omit them or pass the pinned values')
    return merged | pinned or None


def validate_spec(spec):
    """A node check: {outputs: [...]} or the short diff form {verifier?, stage?, review?}."""
    if isinstance(spec, dict) and 'outputs' in spec:
        if set(spec) != {'outputs'} or not isinstance(spec['outputs'], list) or not spec['outputs']:
            raise ValueError('A node check is {"outputs": [...]} with at least one output')
        for entry in spec['outputs']:
            _check_output(entry)
        names = [e['name'] for e in spec['outputs']]
        if len(set(names)) != len(names):
            raise ValueError('Check output names must be unique')
        return spec
    if not isinstance(spec, dict) or set(spec) - SHORT_FIELDS:
        raise ValueError('Node check fields are outputs, or verifier, stage and review')
    if not spec.get('verifier') and not spec.get('review'):
        raise ValueError('A node check needs a verifier, a review or both')  # an advisory-only one is refused below
    _check_output(dict(name='change', kind='diff', **spec))
    return spec


def validate_node_check(node_id, spec):
    """Recheck the selected node's persisted spec under the current execution contract."""
    try:
        validate_spec(spec)
    except ValueError as exc:
        raise CheckError(f'Node {node_id}: {exc}') from exc


def outputs_of(spec):
    """The checked outputs of a spec, short form expanded."""
    if 'outputs' in spec:
        return spec['outputs']
    return [dict(name='change', kind='diff', **spec)]


def effective_spec(task, node):
    """The node's own check, or the task's default for the node's kind."""
    if node.get('check'):
        return node['check']
    constraints = task.get('constraints')
    defaults = constraints.get('node_checks') if isinstance(constraints, dict) else None
    spec = (defaults or {}).get(node['kind'])
    return validate_spec(spec) if spec else None


def checks_for(host, task_id, node_id, output=None):
    rows = host._db.execute('SELECT obs_id, "values", source_artifacts FROM observations WHERE task_id=? AND kind=? '
                            'ORDER BY created, rowid', (task_id, KIND))
    found = []
    for obs_id, values, artifacts in rows:
        values = json.loads(values)
        if values.get('node_id') == node_id and (output is None or values.get('output', 'change') == output):
            found.append(dict(values, obs_id=obs_id, source_artifacts=json.loads(artifacts or '[]')))
    return found


def _later(host, task_id, node):
    """Observation ids recorded after the node's operator reopen, or None when it was never reopened."""
    if not node.get('checks_after'):
        return None
    return {r[0] for r in host._db.execute(
        'SELECT obs_id FROM observations WHERE task_id=? AND rowid > '
        '(SELECT rowid FROM observations WHERE task_id=? AND obs_id=?)', (task_id, task_id, node['checks_after']))}


def current_checks(host, task_id, node, output):
    """The node checks that count: after an operator reopen, only those recorded after it."""
    checks = checks_for(host, task_id, node['node_id'], output)
    later = _later(host, task_id, node)
    return checks if later is None else [c for c in checks if c['obs_id'] in later]


def requests_for(host, task_id, node, output):
    """The host check requests of one output (oldest first), after the node's latest reopen."""
    rows = host._db.execute('SELECT obs_id, "values", host_run FROM observations WHERE task_id=? AND kind=? '
                            'ORDER BY created, rowid', (task_id, REQUEST_KIND))
    later = _later(host, task_id, node)
    found = []
    for obs_id, values, host_run in rows:
        values = json.loads(values)
        if (json.loads(host_run or '{}') and values.get('node_id') == node['node_id'] and values.get('output') == output
                and (later is None or obs_id in later)):
            found.append(dict(values, obs_id=obs_id))
    return found


def generation_of(node, context):
    """What a check is requested under: the node's reopen marker and its admitted final (None for legacy)."""
    context = context or {}
    return dict(reopen=node.get('checks_after'), final=context.get('digest'), final_generation=context.get('generation'))


def decisive(host, task_id, node, output):
    """(the check that decides this output, None) or (None, why not).

    The latest REQUEST decides; the result of an older request (finished late, or before a reopen) stays history.
    Records from before request numbering fall back to the latest check."""
    checks = current_checks(host, task_id, node, output)
    requests = requests_for(host, task_id, node, output)
    if requests:
        latest = requests[-1]
        finished = [c for c in checks if c.get('request_seq') == latest['seq'] and c.get('state') == 'finished']
        if finished:
            return finished[-1], None
        return None, f"node check request {latest['seq']} ({str(latest.get('key', ''))[:12]}) has not finished"
    if not checks:
        return None, 'needs a passing node check (node_check.start)'
    latest = checks[-1]
    if latest.get('state') != 'finished':
        return None, f"node check {latest['obs_id']} has not finished"
    return latest, None


def _context(host, task, node, strict=True):
    """(context, reason): the final or legacy marker a node is checked under, or why there is none."""
    from .final_binding import resolve
    try:
        context, _ = resolve(host, task, node, current_preliminary=strict)
    except ValueError as exc:
        return None, str(exc)
    if context is None:
        return None, 'needs its admitted final node contract (the scheduler finalizes a preliminary contract first)'
    return context, None


def _file_digests(inputs):
    """Content pins for local path and file URI inputs, including references nested in JSON."""
    from jiuwenswarm.ccv2.ccv2 import file_sha
    from urllib.parse import unquote, urlsplit
    files = {}
    values = list(inputs.values())
    while values:
        value = values.pop()
        if isinstance(value, dict):
            uri = value.get('uri')
            if isinstance(uri, str) and 'sha256' in value and not urlsplit(uri).scheme:
                # CCv2 also accepts an artifact locator relative to the calling host's cwd.
                values.append(os.path.abspath(uri))
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str):
            if value.startswith('file:'):
                uri = urlsplit(value)
                if uri.netloc or not os.path.isabs(uri.path):
                    raise CheckError(f'Expected a local absolute file URI: {value}')
                value = unquote(uri.path)
            if not os.path.isabs(value) or value in files:
                continue
            try:
                mode = Path(value).stat().st_mode
                if stat.S_ISREG(mode):
                    files[value] = file_sha(value)
                elif not stat.S_ISDIR(mode):
                    raise CheckError(f'Expected a regular file or directory for verifier input {value}')
            except OSError as exc:
                raise ExecutionError(f'Cannot read verifier input {value}: {exc}') from exc
    return files


def _require_files(files):
    from jiuwenswarm.ccv2.ccv2 import file_sha
    for path, expected in files.items():
        try:
            if not stat.S_ISREG(Path(path).stat().st_mode):
                raise ExecutionError(f'Checked file {path} is no longer a regular file')
            found = file_sha(path)
        except OSError as exc:
            raise ExecutionError(f'Cannot read checked file {path}: {exc}') from exc
        if found != expected:
            raise ExecutionError(f'Checked file {path} changed: expected {expected}, found {found}')


def _candidate_problem(host, task_id, check):
    """At closure, require the checked files and checkout to still match the verdict."""
    verifier = check.get('verifier') or {}
    if verifier and ('inputs_sha256' in check or verifier.get('call')) and 'file_digests' not in check:
        return 'the verifier inputs predate file digest checks; submit a new check'
    try:
        if 'file_digests' in check:
            _require_files(check['file_digests'])
        runner = _scoped_runner(check)
        if runner is not None:
            _require_policy(runner, host.home, dict(check, task_id=task_id))
    except CheckError as exc:
        return str(exc)
    if check.get('kind') != 'diff' or not check.get('working') or not check.get('checkout'):
        return None
    try:
        head = _git(check['checkout'], 'rev-parse', 'HEAD')
        diff = working_diff(check['checkout'])
    except (CheckError, OSError) as exc:
        return f"the checked checkout cannot be read at closure ({exc}); check it again"
    if head != check.get('head') or _sha(diff) != check.get('diff_sha256'):
        return f"the checkout no longer holds the work node check {check['obs_id']} passed; check it again"
    return None


def obligation_results(context, spec, decided):
    """Problems of the decided checks against the node contract's evidence obligations (see the module doc)."""
    from .node_contract import obligation_problems
    contract = (context or {}).get('final')
    # A legacy contract (no preliminary/final split) runs as written: nobody may strengthen it at run time, so
    # its uncovered criteria are its owner's to fix, not a closure failure. A finalized node is held to the rule;
    # the scheduler adds a mandatory judge when it admits a final whose preliminary left one open.
    if not contract or (context or {}).get('legacy'):
        return []
    hooked = {name for name, check in decided.items() if check.get('decided_by') == 'host_hook'}
    found = obligation_problems(contract, hooked)
    obligations = set(contract.get('evidence_obligations') or [])
    entries = {e['name']: e for e in outputs_of(spec)}
    if 'mandatory_checks' in obligations:
        for name, check in sorted(decided.items()):
            entry = entries.get(name) or {}
            if not entry.get('verifier'):
                continue
            verifier = check.get('verifier') or {}
            rows = verifier.get('checks') or []
            claimed = entry.get('stage') or verifier.get('stage_reached')
            limit = STAGES.index(claimed) if claimed in STAGES else len(STAGES) - 1
            if not rows:
                found.append(f'output {name}: mandatory_checks needs the verifier check rows; none were recorded')
            missing = [r.get('name', '?') for r in rows if r.get('status') != 'pass'
                       and (r.get('stage') not in STAGES or STAGES.index(r['stage']) <= limit)]
            if missing:
                found.append(f'output {name}: mandatory_checks: verifier rows at or below {claimed or "the claimed stage"} '
                             f'did not pass: {", ".join(missing)}')
    if 'invocation_observation' in obligations and decided and not any(
            (c.get('verifier') or {}).get('call') or c.get('decided_by') == 'host_hook'
            or c.get('kind') in ('source_bundle', 'image', 'lab_request', 'release') for c in decided.values()):
        found.append('invocation_observation needs a recorded capsule verifier call or host-run record among the '
                     'decided checks')
    if 'captured_input_and_output' in obligations:
        for name, check in sorted(decided.items()):
            if check.get('kind') == 'diff' and not check.get('source_artifacts'):
                found.append(f'output {name}: captured_input_and_output needs the checked diff stored with its check')
    return found


def pending(host, task, node, closing=False):
    """Why this node cannot be done yet, or None. Called inside the plan transaction.

    ``closing``: the node is being marked done now; also require the frozen dispatch binding current and the
    checked candidate unchanged."""
    strict = closing or node.get('state') != 'done'
    context, reason = _context(host, task, node, strict)
    if context is None:
        return reason
    if context.get('legacy'):
        spec = effective_spec(task, node)
    else:
        spec = context['check']
        if node.get('check') != spec:
            return 'the graph check differs from the checks of its admitted final contract'
    if not spec:
        return None
    generation = generation_of(node, context)
    reasons, decided = [], {}
    for entry in outputs_of(spec):
        if not entry.get('required', True):
            continue
        name = entry['name']
        latest, why = decisive(host, task['task_id'], node, name)
        if latest is None:
            reasons.append(f'output {name} {why}' if why.startswith('needs') else f'output {name}: {why}')
            continue
        if latest.get('entry') != entry:
            reasons.append(f"output {name}: the latest node check {latest['obs_id']} used other check settings")
        elif not latest['passed']:
            reasons.append(f"output {name}: the latest node check {latest['obs_id']} failed: {latest['reason']}")
        elif latest['obs_id'] not in node['evidence_ids']:
            reasons.append(f"output {name}: cite the latest passing node check {latest['obs_id']} in evidence_ids")
        elif 'generation' in latest and latest['generation'] != generation:
            reasons.append(f"output {name}: node check {latest['obs_id']} was requested under another final contract "
                           'or before a reopen; check it again')
        else:
            # A record without ``generation`` was written before request numbering (an upgraded store): it keeps
            # the earlier rule. Every check this code starts carries its generation and, under a final, its
            # dispatch binding, and none can start before the final is admitted.
            problem = None
            if closing and not context.get('legacy') and 'generation' in latest:
                from .final_binding import binding_record, require_binding_current
                frozen = binding_record(host, task['task_id'], node['node_id'], latest.get('binding'))
                if frozen is None:
                    problem = f"node check {latest['obs_id']} names no recorded dispatch binding"
                else:
                    try:
                        require_binding_current(host, task['task_id'], node['node_id'], frozen)
                        if entry.get('verifier'):
                            cc, capability = _split(entry['verifier'])
                            verifier = latest.get('verifier') or {}
                            _require_verifier_pin(cc, frozen['releases'], verifier.get('release'))
                            if (verifier.get('cc'), verifier.get('capability')) != (cc, capability):
                                raise ExecutionError(f'Checked verifier differs from the admitted {cc}.{capability}')
                    except ValueError as exc:
                        problem = str(exc)
            if closing and problem is None:
                problem = _candidate_problem(host, task['task_id'], latest)
            if problem:
                reasons.append(f'output {name}: {problem}')
            else:
                decided[name] = latest
    # A done node keeps the closure it passed; checks recorded before request numbering (an upgraded store) do
    # not say who decided them, so they keep the earlier rule too.
    if not reasons and node.get('node_contract') and strict and all('generation' in c for c in decided.values()):
        reasons += obligation_results(context, spec, decided)
    return '; '.join(reasons) or None


def running_problem(host, task, node):
    """Why a node cannot be set running now, or None: a preliminary-contracted node needs its current admitted
    final and a dispatch binding that resolves (dependencies accepted, inputs resolved)."""
    context, reason = _context(host, task, node)
    if context is None:
        return reason
    if context.get('legacy'):
        return None
    from .final_binding import freeze_binding
    try:
        freeze_binding(host, task['task_id'], node['node_id'])
    except ValueError as exc:
        return str(exc)
    return None


def gate(host, task_id, before, after):
    """Refuse a patch that marks a checked node done without its passing checks, or sets a preliminary-contracted
    node running without its admitted final."""
    task = host.get_task(task_id)
    for key, node in after.items():
        previous = (before.get(key) or {}).get('state')
        if node['state'] == 'done' and previous != 'done':
            reason = pending(host, task, node, closing=True)
            if reason:
                raise ValueError(f'Node {key} cannot be done: {reason}')
        elif node['state'] == 'running' and previous != 'running':
            reason = running_problem(host, task, node)
            if reason:
                raise ValueError(f'Node {key} cannot run: {reason}')


def _staged_document(task):
    if not task.get('contract_id'):
        return None, None
    from .node_contract import for_task
    try:
        document = for_task(task)
    except FileNotFoundError:
        return None, None
    return document, (document or {}).get('staged_release')


def accepted_output(host, task_id, node, output):
    """Return the current check that the completed node cites."""
    task = host.get_task(task_id)
    if node['state'] != 'done' or pending(host, task, node):
        raise CheckError(f'Node {node["node_id"]} lacks its current passing checks')
    check, _ = decisive(host, task_id, node, output)
    if not check or not check.get('passed') or check['obs_id'] not in node['evidence_ids']:
        raise CheckError(f'Node {node["node_id"]} has no accepted output {output}')
    return check


def _predecessor(host, task_id, node, contract_id):
    from .taskgraph import plan_get
    matches = [other for other in plan_get(host, task_id)['nodes']
               if other['node_id'] in node['depends_on'] and other.get('node_contract') == contract_id
               and other['state'] == 'done']
    if len(matches) != 1:
        raise CheckError(f'Node {node["node_id"]} needs exactly one completed {contract_id} predecessor')
    return matches[0]


def accepted_stage(host, task_id, node, stage):
    """Resolve a configured stage to the accepted check of this node's predecessor."""
    _, staged = _staged_document(host.get_task(task_id))
    if not staged:
        raise CheckError('This task does not declare staged release')
    stage_id, output = staged[stage].split('.')
    producer = _predecessor(host, task_id, node, stage_id)
    return producer, accepted_output(host, task_id, producer, output)


def accepted_delivery(host, task_id, runtime_node):
    """Resolve the sent lab request accepted by the measurement node's predecessor."""
    document, staged = _staged_document(host.get_task(task_id))
    if not staged:
        raise CheckError('This task does not declare staged release')
    delivery = next(node for node in document['nodes'] if node['kind'] == 'deliver')
    output = next(out['name'] for out in delivery['outputs']
                  if out['kind'] == 'lab_request' and out.get('required', True))
    producer = _predecessor(host, task_id, runtime_node, delivery['node_id'])
    check = accepted_output(host, task_id, producer, output)
    constraints = host.get_task(task_id)['constraints']
    amended = constraints.get('runtime_check_revision')
    if amended:
        proof = amended['measurement']
        expected = (proof['delivery_check_id'], proof['delivery_contract_sha256'], proof['request_id'], proof['package_id'])
        actual = (check['obs_id'], *(check['found'].get(k) for k in ('contract_sha256', 'request_id', 'package_id')))
        if actual != expected or runtime_node['node_id'] != proof['node_id']:
            raise CheckError('The runtime amendment requires the original accepted delivery')
    elif check['found'].get('contract_sha256') != constraints['contract_sha256']:
        raise CheckError('The accepted delivery must use the active pinned contract')
    return check


# ---- what is checked --------------------------------------------------------------------
def _git(checkout, *args, env=None, binary=False):
    done = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True, env=env, check=False)
    if done.returncode:
        raise CheckError(f'git {args[0]} failed: {done.stderr.decode(errors="replace").strip()[:300]}')
    return done.stdout if binary else done.stdout.decode().strip()


def working_diff(checkout):
    """Staged, unstaged and untracked changes against HEAD, without touching the index."""
    with tempfile.TemporaryDirectory(prefix='factory-scratch-') as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / 'index'))
        _git(checkout, 'read-tree', 'HEAD', env=env)
        _git(checkout, 'add', '-A', env=env)
        tree = _git(checkout, 'write-tree', env=env)
    return _git(checkout, 'diff', '--binary', '--full-index', '--no-renames', 'HEAD', tree, binary=True)


def capsule_folder(cc_id, roots=None):
    ccs = Path(__file__).resolve().parent / 'ccs'
    if roots is None:
        roots = [ccs, ccs / 'expert_streaming/components']
    for root in roots:
        for declaration in sorted(Path(root).glob('*/cc.yaml')):
            try:
                if yaml.safe_load(declaration.read_text(encoding='utf-8')).get('id') == cc_id:
                    return declaration.parent
            except (OSError, yaml.YAMLError) as exc:
                raise CheckError(f'Cannot read capsule declaration {declaration}: {exc}') from exc
    raise CheckError(f'No capsule {cc_id}')


def _split(capability):
    cc_id, _, name = capability.rpartition('.')
    return cc_id, name


def _require_verifier_pin(cc, releases, found):
    pin = (releases.get(cc) or {}).get('release')
    if not pin or found != pin:
        raise ExecutionError(f'Capsule {cc} release differs from dispatch: pinned {pin}, found {found}')


def _packet_digest(request):
    # Numbering adds request_seq only after the host has prepared the packet.
    return _sha({k: v for k, v in request.items() if k != 'request_seq'})


def _scoped_runner(request):
    from importlib import import_module
    module = HOST_SCOPED_VERIFIERS.get((request.get('verifier') or {}).get('cc'))
    return import_module(module) if module else None


def _require_policy(runner, home, request):
    try:
        current = runner.approved(home, request)
    except CheckError as exc:
        raise ExecutionError(str(exc)) from exc
    if not current or current != request.get('policy_sha256'):
        raise ExecutionError(f'{request["verifier"]["cc"]} requires operator approval in {runner.POLICY_FILE} '
                             f'for task {request["task_id"]}, node {request["node_id"]} matching the requested policy')


def _materials(bundle, declaration, names):
    out = {}
    for name in names:
        material = (declaration.get('materials') or {}).get(name)
        if not material:
            continue
        text = (Path(bundle) / material['path']).read_text(encoding='utf-8', errors='replace')
        out[name] = text if len(text) <= MAX_MATERIAL else text[:MAX_MATERIAL] + '\n[... truncated by the host]'
    return out


def assess(receipt, stage):
    """Judge the verifier's receipt. A skipped tool check carries missing_tool (the executable name).
    Missing tools and CCv2 UNAVAILABLE checker verdicts raise a retryable ExecutionError at any stage.
    Shipped C++ verifiers that predate missing_tool report an absent compiler as the whole detail "g++ unavailable"
    (or "cmake not found"); a message that may also mean "nothing to compile" is not treated as a missing tool.
    """
    for checker in (receipt.get('assessment') or {}).get('checks', []):
        if checker.get('verdict') == 'UNAVAILABLE':
            raise ExecutionError(f'CCv2 checker unavailable: {checker["id"]}')
    outputs = receipt.get('outputs') or {}
    checks = [c for c in outputs.get('checks') or [] if isinstance(c, dict)]
    for row in checks:
        if 'missing_tool' in row:
            tool = row['missing_tool']
            if not isinstance(tool, str) or not tool.strip():
                raise ExecutionError('Verifier missing_tool must name the unavailable tool')
            raise ExecutionError(f'Verifier tool unavailable: {tool}')
        detail = row.get('detail')
        if isinstance(detail, str) and row.get('status') in ('skipped', 'fail') and (
                re.fullmatch(r'g\+\+ (?:is )?unavailable\.?', detail) or detail == 'cmake not found'):
            raise ExecutionError(f'Verifier could not run its tool check: {detail}')
    if receipt.get('reason') in {'MISSING_IMPLEMENTATION', 'ENVIRONMENT_UNBOUND', 'ENVIRONMENT_CHANGED',
                                  'MISSING_DELEGATE'}:
        details = ', '.join(d['message'] for d in receipt.get('diagnostics', []) if d.get('message'))
        raise ExecutionError(f'CCv2 verifier runtime unavailable ({receipt["reason"]}): {details}')
    if receipt.get('state') != 'succeeded':
        # Carry the diagnostics (for example "Missing input ports: [...]") so the worker can repair the call.
        said = '; '.join(str(d.get('message')) for d in receipt.get('diagnostics') or [] if isinstance(d, dict) and d.get('message'))
        return False, None, f"verifier call {receipt.get('state')}: {receipt.get('reason')}" + (f' ({said[:600]})' if said else '')
    flag = outputs.get('done', outputs.get('verified'))
    if type(flag) is not bool:
        return False, None, 'the verifier gave no pass/fail output (done or verified)'
    failed = [c.get('name', '?') for c in checks if c.get('status') == 'fail']
    reached = max((STAGES.index(c['stage']) for c in checks if c.get('status') == 'pass' and c.get('stage') in STAGES),
                  default=None)
    reached_name = STAGES[reached] if reached is not None else None
    if failed:
        return False, reached_name, 'verifier checks failed: ' + ', '.join(failed)
    if not flag:
        return False, reached_name, 'the verifier reported not done'
    if stage and (reached is None or reached < STAGES.index(stage)):
        return False, reached_name, f'the verifier reached {reached_name or "no stage"}, the node needs {stage}'
    # Rows a verifier did not run (not applicable to this change) do not decide: the stage the node needs is
    # reached only by passing rows (above). They are named in the reason so they stay visible.
    unrun = [f'{row.get("name", "?")} ({row["status"]})' for row in checks if row.get('status') in ('skipped', 'inconclusive')]
    return True, reached_name, 'verifier passed' + (f'; not run: {", ".join(unrun)}' if unrun else '')


def _leaves(value, out):
    """Every JSON value inside ``value`` (objects and arrays too), canonically serialized, into ``out``."""
    if isinstance(value, dict):
        out.add(json.dumps(value, sort_keys=True, default=str))
        for item in value.values():
            _leaves(item, out)
    elif isinstance(value, list):
        out.add(json.dumps(value, sort_keys=True, default=str))
        for item in value:
            _leaves(item, out)
    else:
        out.add(json.dumps(value, sort_keys=True, default=str))


def _bound_value(value, cited):
    """A supplied subject value is one of the cited records' values (or names one of their digests)."""
    if json.dumps(value, sort_keys=True, default=str) in cited:
        return True
    if isinstance(value, dict) and isinstance(value.get('sha256'), str):
        return json.dumps(value['sha256']) in cited
    return False


def _without_narrative(value):
    if isinstance(value, dict):
        return {k: _without_narrative(v) for k, v in value.items() if k not in NARRATIVE_KEYS}
    if isinstance(value, list):
        return [_without_narrative(v) for v in value]
    return value


def review_record(record):
    """The allowlisted view of one cited record an independent reviewer reads: identities, host receipts and
    immutable output content; never a decision's reasoning, a text preview or narrative fields."""
    if 'decision_id' in record:
        return dict(decision_id=record['decision_id'], rev=record.get('rev'),
                    withheld='the builder decision (hypothesis and reasoning) is not shown to the reviewer')
    if 'artifact_id' in record:
        out = {k: record.get(k) for k in ('artifact_id', 'sha256', 'size', 'media_type', 'producer_attempt')}
        if record.get('media_type') == 'application/json' and not record.get('preview_truncated'):
            try:
                out['content'] = _without_narrative(json.loads(record.get('text_preview') or ''))
            except ValueError:
                pass
        return out
    if 'obs_id' in record:
        out = {k: record.get(k) for k in ('obs_id', 'kind', 'source_artifacts', 'confidence')}
        values = record.get('values') or {}
        out['values'] = values if record.get('kind') in HOST_KINDS or record.get('host_run') else _without_narrative(values)
        out['host_run'] = bool(record.get('host_run'))
        return out
    if 'attempt_id' in record:
        out = {k: record.get(k) for k in ('attempt_id', 'kind', 'state', 'result_refs', 'fingerprint')}
        out['request'] = _without_narrative(record.get('request') or {})
        return out
    if 'eval_id' in record:
        return {k: record.get(k) for k in ('eval_id', 'contract_id', 'execution_outcome', 'correctness',
                                            'evidence_completeness')}
    if 'task_id' in record and 'objective' in record:
        return dict(task_id=record['task_id'])
    return {k: record.get(k) for k in ('upload_id', 'sha256', 'ack_state') if k in record}


# ---- the independent reviewer -----------------------------------------------------------
REVIEW_INSTRUCTIONS = '''You are an independent reviewer in a software factory. Another agent made the change below
to complete one step of a task. You did not write it and you have not seen that agent's
reasoning. Judge the change only against the step, its criteria and the method given here.

Look for:
- whether the diff does what the step asks and meets each criterion;
- anything the method requires that is missing (for example: off by default, a switch,
  log markers, a fallback, limits on scope);
- real bugs: wrong logic, missing bounds checks, memory or lifetime errors, races,
  unhandled errors, changed behaviour when the feature is off;
- anything the automatic verifier below could not see (it reads source text only).

Judge only the output this step owes. Later steps build the engine, run it and measure it,
and a lab tests it; do not fail this step because their evidence is not here yet. If the
method asks for such evidence, say which later step must supply it, as "minor".

Do not ask for style changes. A "blocker" means this output is wrong or unsafe as it
stands (it breaks a criterion, can crash, corrupt data or change behaviour when the feature
is off); "major" means it should be fixed but the step can stand; "minor" is advice.
Everything you need is in this message; do not run commands or look for other files.

Reply with JSON only, matching this schema:
{schema}
'''


def review_prompt(packet):
    parts = [REVIEW_INSTRUCTIONS.format(schema=json.dumps(REVIEW_SCHEMA))]
    parts.append('## Task objective\n' + packet['objective'])
    parts.append('## Step to check\n' + json.dumps(packet['step'], indent=1))
    if packet.get('criteria'):
        parts.append('## Criteria for this output\n' + '\n'.join(f'- {c}' for c in packet['criteria']))
    for name, text in packet['materials'].items():
        parts.append(f'## Method material: {name}\n{text}')
    if packet.get('verifier') is not None:
        parts.append('## Automatic verifier result\n' + json.dumps(packet['verifier'], indent=1))
    note = ' (truncated by the host; judge what is shown and say so)' if packet['diff_truncated'] else ''
    if packet.get('subject') == 'records':
        parts.append(f'## Records the output consists of{note}\n```json\n{packet["diff"]}\n```')
    else:
        parts.append(f'## Diff{note}\n```diff\n{packet["diff"]}\n```')
    return '\n\n'.join(parts)


def parse_review(text):
    text = text.strip()
    fenced = re.search(r'```(?:json)?\s*(\{.*\})\s*```', text, re.S)
    if fenced:
        text = fenced.group(1)
    elif not text.startswith('{') and '{' in text:
        text = text[text.index('{'):text.rindex('}') + 1]
    try:
        reply = json.loads(text)
    except ValueError:
        raise CheckError('the reviewer reply is not JSON') from None
    if (not isinstance(reply, dict) or reply.get('verdict') not in ('pass', 'fail')
            or not isinstance(reply.get('findings'), list) or not isinstance(reply.get('summary', ''), str)):
        raise CheckError('the reviewer reply does not match the review schema')
    findings = []
    for finding in reply['findings']:
        if not isinstance(finding, dict) or finding.get('severity') not in SEVERITIES or not isinstance(finding.get('problem'), str):
            raise CheckError('a reviewer finding does not match the review schema')
        findings.append({k: finding.get(k) for k in ('severity', 'file', 'line', 'problem')})
    return dict(verdict=reply['verdict'], summary=reply.get('summary', ''), findings=findings)


def review_passes(review):
    blockers = [f for f in review['findings'] if f['severity'] == 'blocker']
    if review['verdict'] == 'pass' and not blockers:
        return True, 'reviewer passed'
    if blockers:
        return False, f'reviewer found {len(blockers)} blocker(s): ' + '; '.join(f['problem'][:160] for f in blockers[:3])
    return False, 'reviewer verdict fail: ' + review['summary'][:300]


def _clean_env():
    """The reviewer gets no handle on the factory: no store, task, workspace or agent wiring."""
    return {k: v for k, v in os.environ.items() if not k.startswith(('FACTORY_', 'JIUWENSWARM_', 'CCV2_', 'JOBQ_'))}


class CommandReviewer:
    """Any command that reads the prompt on stdin and prints the reply."""
    def __init__(self, command, timeout=600):
        self.argv = shlex.split(command) if isinstance(command, str) else list(command)
        self.timeout, self.identity = timeout, 'cmd:' + ' '.join(self.argv)

    def __call__(self, prompt):
        with tempfile.TemporaryDirectory(prefix='factory-review-') as empty:
            done = subprocess.run(self.argv, input=prompt, capture_output=True, text=True, encoding='utf-8',
                                  timeout=self.timeout, cwd=empty, env=_clean_env())
        if done.returncode:
            raise ExecutionError(f'reviewer command exited {done.returncode}: {done.stderr.strip()[-300:]}')
        return done.stdout


class CodexReviewer:
    """A fresh, ephemeral Codex session in a read-only sandbox and an empty directory."""
    def __init__(self, model=None, timeout=600, codex='codex'):
        self.model, self.timeout, self.codex = model, timeout, codex
        self.identity = 'codex-exec' + (f':{model}' if model else '')

    def __call__(self, prompt):
        env = _clean_env()
        with tempfile.TemporaryDirectory(prefix='factory-review-') as empty, \
                tempfile.TemporaryDirectory(prefix='factory-review-home-') as private:
            login = None if env.get('CODEX_HOME') else _codex_login()
            if login is not None and login != Path.home() / '.codex/auth.json':
                # The sign-in is the app's: a private copy outside the reviewer's sandbox, removed afterwards.
                os.chmod(private, 0o700)
                shutil.copyfile(login, Path(private) / 'auth.json')
                env['CODEX_HOME'] = private
            schema, reply = Path(empty) / '.schema.json', Path(empty) / '.reply.json'
            schema.write_text(json.dumps(REVIEW_SCHEMA))
            argv = [self.codex, 'exec', '--ephemeral', '--skip-git-repo-check', '-s', 'read-only', '-C', empty,
                    '--output-schema', str(schema), '-o', str(reply)]
            if self.model:
                argv += ['-m', self.model]
            done = subprocess.run(argv + ['-'], input=prompt, capture_output=True, text=True, encoding='utf-8',
                                  timeout=self.timeout, cwd=empty, env=env)
            if done.returncode:
                raise ExecutionError(f'codex exec exited {done.returncode}: {done.stderr.strip()[-300:]}')
            return reply.read_text(encoding='utf-8') if reply.exists() else done.stdout


class OpenAIReviewer:
    """Any OpenAI-compatible /chat/completions endpoint, standard library only."""
    def __init__(self, base_url, model, timeout=600, api_key_env='FACTORY_REVIEW_API_KEY'):
        self.url, self.model, self.timeout, self.api_key_env = base_url.rstrip('/') + '/chat/completions', model, timeout, api_key_env
        self.identity = f'openai:{base_url.rstrip("/")}|{model}'

    def __call__(self, prompt):
        body = json.dumps({'model': self.model, 'temperature': 0, 'messages': [{'role': 'user', 'content': prompt}]}).encode()
        headers = {'Content-Type': 'application/json'}
        if os.environ.get(self.api_key_env):
            headers['Authorization'] = 'Bearer ' + os.environ[self.api_key_env]
        with urllib.request.urlopen(urllib.request.Request(self.url, body, headers), timeout=self.timeout) as reply:
            return json.loads(reply.read().decode())['choices'][0]['message']['content']


def default_reviewer():
    """FACTORY_REVIEW_CMD, then an OpenAI-compatible endpoint, then the codex CLI; else None."""
    timeout = float(os.environ.get('FACTORY_REVIEW_TIMEOUT', 600))
    if os.environ.get('FACTORY_REVIEW_CMD'):
        return CommandReviewer(os.environ['FACTORY_REVIEW_CMD'], timeout)
    if os.environ.get('FACTORY_REVIEW_OPENAI_BASE_URL'):
        if not os.environ.get('FACTORY_REVIEW_MODEL'):
            raise CheckError('FACTORY_REVIEW_OPENAI_BASE_URL needs FACTORY_REVIEW_MODEL')
        return OpenAIReviewer(os.environ['FACTORY_REVIEW_OPENAI_BASE_URL'], os.environ['FACTORY_REVIEW_MODEL'], timeout)
    if shutil.which('codex') and (os.environ.get('CODEX_HOME') or _codex_login() is not None):
        return CodexReviewer(os.environ.get('FACTORY_REVIEW_MODEL'), timeout)
    return None


def _codex_login():
    from .scheduler_agent import operator_login
    return operator_login()


# ---- running a check --------------------------------------------------------------------
def _spawn(argv, **options):
    """Start the background worker of a check (detached)."""
    return subprocess.Popen(argv, **options)


class NodeChecks:
    def __init__(self, store, reviewer=None, ccs_roots=None):
        self.store, self.ccs_roots = store, ccs_roots
        self._reviewer = reviewer

    @property
    def reviewer(self):
        if self._reviewer is None:
            self._reviewer = default_reviewer()
        return self._reviewer

    def _root(self):
        return self.store.home / 'node-checks'

    def _node(self, task_id, node_id):
        from .taskgraph import plan_get
        nodes = {n['node_id']: n for n in plan_get(self.store, task_id)['nodes']}
        if node_id not in nodes:
            raise CheckError(f'No node {node_id}')
        node = nodes[node_id]
        if node['state'] in {'done', 'cancelled', 'superseded'}:
            raise CheckError(f'Node {node_id} is {node["state"]}')
        return node

    def _entry(self, task, node, output, context=None):
        if context and not context.get('legacy'):
            spec = context['check']  # derived from the exact admitted final
            if node.get('check') != spec:
                raise CheckError(f'Node {node["node_id"]}: the graph check differs from its admitted final contract')
        else:
            spec = effective_spec(task, node)
        if not spec:
            raise CheckError(f'Node {node["node_id"]} has no check; plan it from a node contract or add one')
        validate_node_check(node['node_id'], spec)
        entries = outputs_of(spec)
        if output is None:
            if len(entries) != 1:
                raise CheckError(f'Node {node["node_id"]} checks several outputs; name one of: ' + ', '.join(e['name'] for e in entries))
            return entries[0]
        for entry in entries:
            if entry['name'] == output:
                return entry
        raise CheckError(f'Node {node["node_id"]} has no checked output {output}')

    def start(self, task_id, node_id, output=None, checkout=None, diff_path=None, verifier_inputs=None, refs=None,
              background=True):
        """Check one output of a node. Diffs run in the background; host checks run at once."""
        from .final_binding import freeze_binding, require_for_node
        task = self.store.get_task(task_id)
        node = self._node(task_id, node_id)
        host = getattr(self.store, '_store', self.store)
        try:  # a preliminary-contracted node is checked only under its current admitted final
            context = require_for_node(host, task, node, purpose='its node check')
        except ValueError as exc:
            raise CheckError(str(exc)) from None
        entry = self._entry(task, node, output, context)
        document, staged = _staged_document(task)
        port = f'{node.get("node_contract")}.{entry["name"]}'
        checkpoint = (task.get('constraints') or {}).get('dispatch_checkpoint')
        from .extensions import NOT_HANDLED, task_hooks
        input_hooks = task_hooks('check_inputs', task)
        if staged or checkpoint or input_hooks:
            from .taskgraph import dispatch_precondition
            dispatch_precondition(self.store, task_id, node_id)
        if entry.get('stage') in LAB_STAGES and not (staged and port == staged['runtime_stage']):
            raise CheckError(f'Output {entry["name"]} needs {entry["stage"]}, a lab-stage check: node checks in the task '
                             'graph run without target hardware or a full model. Deliver through the lab manager and '
                             'judge it at the staged release (runtime_stage reads the validated lab report).')
        binding = None
        if not context.get('legacy'):  # the identities this node was dispatched against, frozen once
            try:
                binding = freeze_binding(host, task_id, node_id, ccs_roots=self.ccs_roots)
            except ValueError as exc:
                raise CheckError(str(exc)) from None
        supplied = dict(verifier_inputs or {})
        worker_keys = set()  # the verifier inputs the worker supplied (host-bound inputs are authoritative)
        bound = NOT_HANDLED
        for hook, config in input_hooks:  # extension-owned host-bound inputs (extensions.py)
            bound = hook(self, host, task, config, node, entry, checkout, diff_path, verifier_inputs, refs)
            if bound is not NOT_HANDLED:
                break
        if bound is not NOT_HANDLED:
            verifier_inputs = bound
        elif staged and port == staged['runtime_stage']:
            measured = self._runtime_measurement(task_id, node, refs)
            post_load = task['constraints'].get('runtime_check_revision')
            approved = {'measurements': measured}
            if post_load:
                approved['policy'] = post_load['policy']
            if verifier_inputs and any(k not in approved or approved[k] != v for k, v in verifier_inputs.items()):
                raise CheckError('The runtime verifier takes the host measurement and the pinned scoring policy')
            verifier_inputs = approved
        elif checkpoint and entry.get('verifier') == 'engine.gpu_kernel_lab.verify_candidate':
            if verifier_inputs:
                raise CheckError('The candidate verifier takes only host-bound inputs; cite the ready artifacts and checks in refs')
            verifier_inputs = self._candidate_inputs(task, node, checkpoint, refs)
        elif staged and entry.get('verifier'):
            verifier_inputs, host_keys = self._stage_inputs(task, node, document, port, verifier_inputs, with_keys=True)
            worker_keys = set(supplied) - host_keys
        else:
            worker_keys = set(supplied)
        if verifier_inputs and not entry.get('verifier'):
            raise CheckError(f'Output {entry["name"]} has no capsule verifier to take verifier_inputs')
        verifier_inputs = pin_inputs(entry, verifier_inputs)
        if (staged or checkpoint) and verifier_inputs:
            from .config import expand_sources
            verifier_inputs = expand_sources(verifier_inputs)
        request_context = dict(generation=generation_of(node, context), binding=(binding or {}).get('digest'),
                               releases=binding['releases'] if binding is not None else None,
                               background=background, worker_keys=sorted(worker_keys))
        if entry['kind'] != 'diff':
            if checkout or diff_path:
                raise CheckError(f'Output {entry["name"]} is a {entry["kind"]}; pass refs, not a checkout')
            if verifier_inputs and not (entry['kind'] == 'evidence' and entry.get('verifier')):
                raise CheckError(f'Output {entry["name"]} has no capsule verifier to take verifier_inputs')
            if entry['kind'] == 'evidence' and (entry.get('review') or entry.get('verifier')):
                return self._start_records(task, node, entry, refs, request_context, verifier_inputs)
            return self._result(self.host_check(task, node, entry, refs, request_context))
        if not checkout:
            raise CheckError(f'Output {entry["name"]} is a diff: pass the checkout')
        return self._start_diff(task, node, entry, checkout, diff_path, verifier_inputs, request_context)

    def _stage_inputs(self, task, node, document, port, supplied, with_keys=False):
        from .node_contract import node as contract_node
        host = getattr(self.store, '_store', self.store)
        task_id = task['task_id']
        contract = contract_node(document, node.get('node_contract')) or {}
        values = {}
        for edge in contract.get('inputs', []):
            predecessor, separator, output = edge['from'].partition('.')
            if not separator:
                continue
            source = contract_node(document, predecessor)
            if not any(v['output'] == output and v.get('seal') for v in source['verifiers']):
                continue
            producer = _predecessor(host, task_id, node, predecessor)
            accepted = accepted_output(host, task_id, producer, output)
            artifact_id = accepted['verifier']['sealed_artifact']
            values[edge['name']] = json.loads(self.store.artifact_bytes(task_id, artifact_id))
        if port == document['staged_release']['factory_stage']:
            images = [entry for entry in outputs_of(node['check']) if entry['kind'] == 'image' and entry.get('required', True)]
            if len(images) != 1:
                raise CheckError('The factory stage needs one checked image output from its build')
            image_check, _ = decisive(host, task_id, node, images[0]['name'])
            if not image_check or not image_check['passed'] or image_check['entry'] != images[0]:
                raise CheckError('Pass the image output check before verifying the factory stage')
            build_id = image_check['found']['build_attempt_id']
            values['build_record'] = json.loads(self.store.artifact_bytes(task_id, build_id + ':build-record'))
        supplied = supplied or {}
        if any(key in supplied and supplied[key] != value for key, value in values.items()):
            raise CheckError('The stage verifier inputs disagree with accepted host evidence')
        merged = dict(supplied, **values) or None
        return (merged, set(values)) if with_keys else merged

    def _candidate_inputs(self, task, node, checkpoint, refs):
        from .dispatch_gate import checked_trace
        from .taskgraph import plan_get

        task_id = task['task_id']
        host = getattr(self.store, '_store', self.store)
        nodes = {item['node_id']: item for item in plan_get(host, task_id)['nodes']}
        trace_check, trace = checked_trace(host, task_id, checkpoint, nodes)
        if not trace['may_build'] or checkpoint['node_id'] not in node['depends_on']:
            raise CheckError('The candidate fixtures require their accepted eligible trace predecessor')

        patch_entry = next((out for out in outputs_of(node['check'])
                            if out['name'] == 'candidate_patch' and out['kind'] == 'diff'
                            and out.get('required', True)), None)
        patch, _ = decisive(host, task_id, node, 'candidate_patch')
        patch = patch or {}
        if (not patch_entry or patch.get('state') != 'finished' or not patch.get('passed')
                or patch.get('entry') != patch_entry):
            raise CheckError('Complete the current candidate_patch output check before verifying fixtures')
        patch_digest = patch['diff_sha256']
        artifacts = (self.store.read_artifact(task_id, aid) for aid in patch['source_artifacts'])
        diffs = [item for item in artifacts
                 if item['media_type'] == 'text/x-diff' and item['sha256'] == patch_digest]
        if len(diffs) != 1:
            raise CheckError('The current candidate_patch check does not identify exactly one verified diff')

        proof = self._evidence(task, node, refs)['evidence_ids']
        if trace_check['obs_id'] not in proof or patch['obs_id'] not in proof:
            raise CheckError('Cite the accepted dispatch trace and the current candidate_patch check together')
        receipt_records = [self.store.read(task_id, eid) for eid in set(proof)]
        receipts = [item for item in receipt_records if item.get('kind') == 'operator_input'
                    and item.get('values', {}).get('key') == 'candidate_fixture_receipt']
        if len(receipts) != 1:
            raise CheckError('Cite one host-imported candidate_fixture_receipt operator input')
        receipt = receipts[0]
        artifact_id = receipt['values'].get('artifact_id')
        if not artifact_id or artifact_id not in receipt['source_artifacts']:
            raise CheckError('The fixture receipt is not linked to its operator input')
        fixture = self.store.read_artifact(task_id, artifact_id)
        if fixture['media_type'] != 'application/json' or fixture['sha256'] != receipt['values'].get('sha256'):
            raise CheckError('The fixture receipt does not match its host-pinned JSON digest')

        def pin(artifact):
            return dict(uri=(host.home / artifact['location']).resolve().as_uri(), sha256=artifact['sha256'])

        return dict(dispatch_trace=trace, candidate_patch=pin(diffs[0]), fixture_receipt=pin(fixture))

    # -- diff outputs --------------------------------------------------------------------
    def _start_diff(self, task, node, entry, checkout, diff_path, verifier_inputs, context):
        task_id, node_id = task['task_id'], node['node_id']
        if set(verifier_inputs or {}) & {'checkout', 'diff_path'}:
            raise CheckError('checkout and diff_path are set by the host from the work being checked, not in verifier_inputs')
        checkout = Path(checkout).expanduser().resolve()
        head = _git(checkout, 'rev-parse', 'HEAD')
        diff = Path(diff_path).expanduser().read_bytes() if diff_path else working_diff(checkout)
        if not diff.strip():
            raise CheckError('There is no change to check')
        verifier = self._prepare_verifier(entry, context['releases'])
        if diff_path and verifier and 'diff_path' not in self._takes(verifier)[0]:
            # The pass would be attributed to the patch, but this verifier reads only the checkout.
            raise CheckError(f'{verifier["cc"]}.{verifier["capability"]} reads the checkout, not a patch; apply the patch '
                             'to the checkout and check the checkout instead of passing diff_path')
        subjects = self._admit_subject_inputs(entry, verifier, verifier_inputs, context['worker_keys'], None)
        reviewer = self._reviewer_identity(entry)
        diff_sha = _sha(diff)
        inputs_sha = _sha(verifier_inputs or {})
        files = _file_digests(verifier_inputs or {})
        key = _sha(dict(format=FORMAT, task=task_id, node=node_id, entry=entry, head=head, diff=diff_sha,
                        working=not diff_path, file_digests=files,
                        verifier=verifier, inputs=verifier_inputs or {}, reviewer=reviewer,
                        generation=context['generation'], binding=context['binding']))
        request = dict(format=FORMAT, key=key, task_id=task_id, node_id=node_id, output=entry['name'], entry=entry,
                       kind='diff', checkout=str(checkout), head=head, working=not diff_path, diff_sha256=diff_sha,
                       diff_bytes=len(diff), verifier=verifier, verifier_inputs=verifier_inputs or {}, reviewer=reviewer,
                       inputs_sha256=inputs_sha, file_digests=files, subject_inputs=subjects, generation=context['generation'],
                       binding=context['binding'])
        return self._launch(request, diff, context['background'])

    def _takes(self, verifier):
        """(ports, defs) of the verifier capability's declared inputs."""
        from jiuwenswarm.ccv2.ccv2 import Host
        declaration, _ = Host(self.store.home / 'ccstore').release(verifier['release'])
        return declaration['capabilities'][verifier['capability']].get('takes') or {}, declaration.get('defs') or {}

    def _admit_subject_inputs(self, entry, verifier, inputs, worker_keys, records):
        """The verifier inputs a worker may supply: required subject ports of the verifier, never a policy input.

        The contract owns policy (pinned values: targets, tolerances, switches); an optional port the contract did
        not pin is a policy switch and is refused, as is a key the verifier does not take. For an evidence output
        each supplied subject value must be one of the cited records (``records``). Returns the subject keys."""
        pinned = set(entry.get('inputs') or {})
        keys = sorted(set(worker_keys or ()) - pinned)
        if not keys:
            return []
        if not verifier:
            raise CheckError(f'Output {entry["name"]} has no capsule verifier to take verifier_inputs')
        from jiuwenswarm.ccv2.ccv2 import port
        takes, defs = self._takes(verifier)
        problems = []
        for key in keys:
            if key not in takes:
                problems.append(f'{key} is not an input of {verifier["cc"]}.{verifier["capability"]}')
            elif port(takes[key], defs)['optional']:
                problems.append(f'{key} is an optional (policy) input; only the node contract may set it')
        if problems:
            raise CheckError(f'Output {entry["name"]}: verifier inputs refused: ' + '; '.join(problems))
        if records is not None:
            cited = set()
            _leaves(records, cited)
            unbound = [key for key in keys if not _bound_value(inputs[key], cited)]
            if unbound:
                raise CheckError(f'Output {entry["name"]}: verifier inputs {", ".join(unbound)} are not among the cited '
                                 'records; the subject a verifier checks must be the output the node cites')
        return keys

    def _reviewer_identity(self, entry):
        """Who reviews this output: None without a review. A blocking review needs a configured reviewer; an
        advisory one runs without (the check records that no reviewer was there)."""
        if not entry.get('review'):
            return None
        try:
            reviewer = self.reviewer
        except CheckError:
            if entry['review'] == ADVISORY:
                return None
            raise
        if reviewer is None:
            if entry['review'] == ADVISORY:
                return None
            raise CheckError('No reviewer is configured (FACTORY_REVIEW_CMD, FACTORY_REVIEW_OPENAI_BASE_URL or codex on PATH)')
        return reviewer.identity

    def _prepare_verifier(self, entry, releases):
        """The sealed capsule release that verifies this output, or None when the output names no verifier."""
        if not entry.get('verifier'):
            return None
        from jiuwenswarm.ccv2.ccv2 import Host
        cc_id, capability = _split(entry['verifier'])
        host = Host(self.store.home / 'ccstore')
        release = None if releases is None else releases[cc_id]['release']
        try:
            if releases is None:
                release = host.prepare(capsule_folder(cc_id, self.ccs_roots))
            declaration, _ = host.release(release)
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise ExecutionError(f'Cannot prepare verifier {cc_id}, release {release}: {exc}') from exc
        if declaration['id'] != cc_id:
            raise ExecutionError(f'Expected capsule {cc_id}, release {release} contains {declaration["id"]}')
        if capability not in declaration['capabilities']:
            raise CheckError(f'{cc_id} has no capability {capability}')
        return dict(cc=cc_id, capability=capability, release=release)

    def _start_records(self, task, node, entry, refs, context, verifier_inputs):
        """An evidence output with a capsule verifier, a review or both: the host checks the records exist,
        the capsule's verifier inspects the artifact they name (for example a model pack manifest), then a
        reviewer reads an allowlisted view of the records and the verifier's checks."""
        if set(verifier_inputs or {}) & {'checkout', 'diff_path'}:
            raise CheckError('checkout and diff_path are not verifier inputs of an evidence output')
        try:
            self._evidence(task, node, refs)
        except (CheckError, ValueError) as exc:
            values = dict(format=FORMAT, node_id=node['node_id'], output=entry['name'], kind='evidence', entry=entry,
                          key=_sha(dict(node=node['node_id'], entry=entry, refs=refs)), state='finished', passed=False,
                          outcome='fail', refs=refs, reason=str(exc), seconds={}, started=time.time(),
                          generation=context['generation'], binding=context['binding'])
            values['request_seq'] = self._request(task['task_id'], node['node_id'], entry['name'], values)
            return self._result(self._close(task['task_id'], node['node_id'], values, []))
        reviewer = self._reviewer_identity(entry)
        verifier = self._prepare_verifier(entry, context['releases'])
        records = [self.store.read(task['task_id'], ref) for ref in refs['evidence_ids']]
        subjects = self._admit_subject_inputs(entry, verifier, verifier_inputs, context['worker_keys'], records)
        subject = json.dumps([review_record(r) for r in records], indent=1, sort_keys=True, default=str).encode()
        provenance = (task.get('constraints') or {}).get('runtime_check_revision')
        if provenance and (node['node_id'] != provenance['measurement']['node_id']
                           or (verifier_inputs or {}).get('policy') != provenance['policy']):
            provenance = None
        files = _file_digests(verifier_inputs or {})
        full = _sha(json.dumps(records, sort_keys=True, default=str).encode())
        key = _sha(dict(format=FORMAT, task=task['task_id'], node=node['node_id'], entry=entry, records=full,
                        subject=_sha(subject), file_digests=files,
                        verifier=verifier, inputs=verifier_inputs or {}, reviewer=reviewer,
                        generation=context['generation'], binding=context['binding'],
                        **({'runtime_check_revision': provenance} if provenance else {})))
        request = dict(format=FORMAT, key=key, task_id=task['task_id'], node_id=node['node_id'], output=entry['name'],
                       entry=entry, kind='evidence', refs=refs, head=None, working=False, diff_sha256=_sha(subject),
                       diff_bytes=len(subject), verifier=verifier, verifier_inputs=verifier_inputs or {}, reviewer=reviewer,
                       inputs_sha256=_sha(verifier_inputs or {}), subject_inputs=subjects, records_sha256=full, file_digests=files,
                       generation=context['generation'], binding=context['binding'])
        if provenance:
            request['runtime_check_revision'] = provenance
        return self._launch(request, subject, context['background'])

    def _request(self, task_id, node_id, output, request):
        """Number a new check request of one output, atomically; only the latest request decides closure."""
        host = getattr(self.store, '_store', self.store)
        with host._transaction():
            last = host._db.execute(
                """SELECT "values" FROM observations WHERE task_id=? AND kind=?
                   AND json_extract("values", '$.node_id')=? AND json_extract("values", '$.output')=?
                   ORDER BY rowid DESC LIMIT 1""", (task_id, REQUEST_KIND, node_id, output)).fetchone()
            latest = json.loads(last[0]) if last else None
            digest = _packet_digest(request)
            if 'request_seq' in request:
                if latest is None or request['request_seq'] != latest['seq']:
                    return None  # an intervening request superseded this retry
                if latest.get('packet_sha256') != digest:
                    raise ExecutionError('Cannot retry a packet that differs from its host reservation')
            seq = latest['seq'] + 1 if latest else 1
            host._insert('observations', dict(
                obs_id=f'node-check-request:{node_id}:{output}:{seq}', task_id=task_id, source_artifacts=[],
                kind=REQUEST_KIND, values=dict(node_id=node_id, output=output, seq=seq, key=request.get('key'),
                                               generation=request.get('generation'), binding=request.get('binding'),
                                               packet_sha256=digest),
                error={}, host_run=dict(by='node_check'), confidence=None,
                limitations='A node check request; its result decides only while it is the latest request.',
                created=time.time()))
        return seq

    def _launch(self, request, subject, background):
        runner = _scoped_runner(request)
        approved = runner.approved(self.store.home, request) if runner else None
        if runner and 'request_seq' not in request:
            request['policy_sha256'] = approved
            request['key'] = _sha(dict(work=request['key'], policy=approved))
        task_id, node_id, entry, key = request['task_id'], request['node_id'], request['entry'], request['key']
        work = self._root() / key[:32]
        work.mkdir(parents=True, exist_ok=True)
        cached = self._reusable(task_id, node_id, entry['name'], key)
        if cached and (runner is None or approved and approved == request['policy_sha256']):
            self._same_work(request)
            if runner:
                _require_policy(runner, self.store.home, request)
            seq = self._request(task_id, node_id, entry['name'], request)
            if seq is None:
                return dict(check_id=key[:32], state='superseded')
            values = {k: v for k, v in cached.items() if k not in ('obs_id', 'source_artifacts')}
            row = self._record(task_id, node_id, dict(values, reused_from=cached['obs_id'], request_seq=seq),
                               cached['source_artifacts'])
            return self._result(row, cached=True)
        claim = work / 'running'
        try:
            fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(time.time()).encode())
            os.close(fd)
        except FileExistsError:
            if time.time() - claim.stat().st_mtime < float(os.environ.get('FACTORY_REVIEW_TIMEOUT', 600)) + 900:
                return dict(check_id=key[:32], node_id=node_id, output=entry['name'], state='running')
            claim.write_text(str(time.time()))  # a stale claim from a worker that died
        try:
            seq = self._request(task_id, node_id, entry['name'], request)
        except Exception:
            claim.unlink()
            raise
        if seq is None:
            claim.unlink()
            return dict(check_id=key[:32], state='superseded')
        request['request_seq'] = seq
        (work / 'patch.diff').write_bytes(subject)
        (work / 'request.json').write_text(json.dumps(request, indent=1))
        if not background:
            return self._result(self.work(work))
        # Recorded first, so the node cannot close on an older pass while this check runs.
        self._record(task_id, node_id, dict(format=FORMAT, node_id=node_id, output=entry['name'], kind=request['kind'],
                                            entry=entry, key=key, state='running', passed=False,
                                            reason='check running', seconds={}, request_seq=request['request_seq'],
                                            generation=request.get('generation'), binding=request.get('binding')), [])
        log = (work / 'worker.log').open('ab')
        _spawn([sys.executable, '-m', 'jiuwenswarm.factory.node_check', 'work', str(work)],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         env=dict(os.environ, FACTORY_HOME=str(self.store.home), PYTHONPATH=os.pathsep.join(
                             filter(None, [str(Path(__file__).resolve().parents[2]), os.environ.get('PYTHONPATH')]))))
        return dict(check_id=key[:32], node_id=node_id, output=entry['name'], state='running')

    def _reusable(self, task_id, node_id, output, key):
        """A finished verdict of exactly this work (key: subject, settings, verifier release, reviewer, final,
        dispatch binding and reopen generation), or None. A check that could not run is never reused."""
        same = [c for c in checks_for(self.store, task_id, node_id, output)
                if c.get('key') == key and c.get('state') == 'finished' and c.get('outcome') != 'error'
                and not str(c.get('reason', '')).startswith('check could not run')]
        return same[-1] if same else None

    def _record(self, task_id, node_id, values, artifacts):
        seq = len(checks_for(self.store, task_id, node_id)) + 1
        limits = ('Host-run checks of one node output: a capsule verifier and an independent reviewer with a separate '
                  'context for changes, host record checks for builds and lab requests. None runs the real model or measures speed.')
        row = self.store.append_observation(task_id, dict(
            obs_id=f'node-check:{node_id}:{values["output"]}:{seq}:{values["key"][:8]}', kind=KIND, values=values,
            source_artifacts=artifacts, limitations=limits))
        return dict(row['values'], obs_id=row['obs_id'], source_artifacts=artifacts)

    def work(self, work):
        """Run a prepared diff check; always records an observation, pass or fail."""
        work = Path(work)
        request = json.loads((work / 'request.json').read_text())
        task_id, node_id, entry = request['task_id'], request['node_id'], request['entry']
        diff = (work / 'patch.diff').read_bytes()
        values = dict(format=FORMAT, node_id=node_id, output=entry['name'], kind=request['kind'], entry=entry, key=request['key'],
                      state='finished', passed=False, outcome='fail', head=request['head'], diff_sha256=request['diff_sha256'],
                      diff_bytes=request['diff_bytes'], verifier=None, review=None, seconds={}, started=time.time())
        for field in ('request_seq', 'generation', 'binding', 'inputs_sha256', 'subject_inputs', 'records_sha256',
                      'file_digests', 'policy_sha256'):
            if field in request:
                values[field] = request[field]
        if request['kind'] == 'diff':
            values.update(checkout=request['checkout'], working=request['working'])
        if request.get('runtime_check_revision'):
            values['runtime_check_revision'] = request['runtime_check_revision']
        artifacts = []
        try:
            host = getattr(self.store, '_store', self.store)
            reservation_id = f'node-check-request:{node_id}:{entry["name"]}:{request["request_seq"]}'
            reservation = host._get('observations', task_id, reservation_id)
            if (reservation['kind'] != REQUEST_KIND or not reservation['host_run']
                    or reservation['values'].get('packet_sha256') != _packet_digest(request)):
                raise ExecutionError('The prepared packet differs from the host check request; submit a new check')
            if _sha(diff) != request['diff_sha256']:
                raise CheckError('the diff changed after the check was requested')
            if request['kind'] == 'diff':
                artifacts.append(self.store.put_artifact(task_id, f'node-check-{request["key"][:24]}-diff', diff,
                                                         'text/x-diff', None)['artifact_id'])
            else:
                values['refs'] = request['refs']
            if request['verifier']:
                t = time.time()
                values['verifier'] = self._verify(request, work)
                if values['verifier'].get('sealed_artifact'):
                    artifacts.append(values['verifier']['sealed_artifact'])
                values['seconds']['verifier'] = round(time.time() - t, 3)
                if not values['verifier']['passed']:
                    if values['verifier'].get('error'):
                        values['outcome'] = 'error'
                    values['reason'] = values['verifier']['reason']
                    return self._close(task_id, node_id, values, artifacts, work)
            advisory = entry.get('review') == ADVISORY
            if entry.get('review'):
                t = time.time()
                if advisory:
                    values['review'], reply_artifacts = self._advisory_review(request, diff, values['verifier'])
                else:
                    values['review'], reply_artifacts = self._review(request, diff, values['verifier'])
                artifacts += reply_artifacts
                values['seconds']['review'] = round(time.time() - t, 3)
                if not values['review']['passed'] and not advisory:
                    values['reason'] = values['review']['reason']
                    return self._close(task_id, node_id, values, artifacts, work)
            self._same_work(request)  # the work must still match after review
            values.update(passed=True, outcome='pass', reason='passed')
            if advisory:
                values['reason'] = 'passed; advisory review (does not decide): ' + values['review']['reason']
        except (ExecutionError, OSError, subprocess.TimeoutExpired) as exc:
            values.update(outcome='error', reason=f'check could not run: {exc}')  # retryable; never reused
        except CheckError as exc:
            values['reason'] = f'check could not run: {exc}'
        except Exception as exc:  # noqa: BLE001 - a crashed reviewer or verifier is an execution error, not a verdict
            values.update(outcome='error', reason=f'check could not run: {type(exc).__name__}: {str(exc)[:300]}')
        return self._close(task_id, node_id, values, artifacts, work)

    @staticmethod
    def failure(values):
        """What a scheduler rerunning the node reads from a failed check: the failed verifier rows, the cited
        evidence, the capsule verifier result, the reviewer findings and the candidate identity, as data."""
        verifier = values.get('verifier') or {}
        review = values.get('review') or {}
        refs = values.get('refs') if isinstance(values.get('refs'), dict) else {}
        return dict(
            outcome=values.get('outcome', 'fail'), reason=values.get('reason'), output=values.get('output'),
            failed_checks=[dict(name=c.get('name'), stage=c.get('stage'), detail=c.get('detail'))
                           for c in verifier.get('checks') or [] if c.get('status') != 'pass'],
            evidence_ids=list(refs.get('evidence_ids') or []),
            verifier={k: verifier.get(k) for k in ('cc', 'capability', 'release', 'call', 'state', 'passed',
                                                   'stage_reached', 'reason')} if verifier else None,
            review_findings=list(review.get('findings') or []), review_verdict=review.get('verdict'),
            candidate={k: values.get(k) for k in ('kind', 'head', 'diff_sha256', 'working', 'checkout', 'refs',
                                                  'inputs_sha256', 'records_sha256', 'binding', 'generation')
                       if values.get(k) is not None})

    def _close(self, task_id, node_id, values, artifacts, work=None):
        values['seconds']['total'] = round(time.time() - values['started'], 3)
        if values.get('state') == 'finished' and not values.get('passed'):
            values['failure'] = self.failure(values)
        row = self._record(task_id, node_id, values, artifacts)
        if work is not None:
            try:
                (Path(work) / 'running').unlink()
            except FileNotFoundError:
                pass
        return row

    def _same_work(self, request):
        """The checkout still holds exactly the work the check was asked about."""
        _require_files(request['file_digests'])
        if request['kind'] == 'evidence':
            return
        if _git(request['checkout'], 'rev-parse', 'HEAD') != request['head']:
            raise CheckError('the checkout moved to another commit after the check was requested')
        if request['working'] and _sha(working_diff(request['checkout'])) != request['diff_sha256']:
            raise CheckError('the checkout changed after the check was requested')

    def _verify(self, request, work):
        self._same_work(request)
        verifier = request['verifier']
        cc = verifier['cc']
        if request.get('binding') is not None:
            from .final_binding import binding_record, require_binding_current, require_final
            task_id, node_id = request['task_id'], request['node_id']
            binding = binding_record(self.store, task_id, node_id, request['binding'])
            if binding is None:
                raise ExecutionError(f'No recorded dispatch binding {request["binding"]} for node {node_id}')
            final = require_final(self.store, task_id, node_id, purpose='verifier execution')
            entry = self._entry(self.store.get_task(task_id), self._node(task_id, node_id), request['output'], final)
            cc, capability = _split(entry['verifier'])
            _require_verifier_pin(cc, binding['releases'], verifier['release'])
            verifier = dict(cc=cc, capability=capability, release=binding['releases'][cc]['release'])
            if request['entry'] != entry or request['verifier'] != verifier:
                raise ExecutionError('The prepared verifier differs from the admitted node contract')
            request = dict(request, verifier=verifier, entry=entry)
            try:
                require_binding_current(self.store, task_id, node_id, binding)
            except ValueError as exc:
                raise ExecutionError(str(exc)) from exc
        runner = _scoped_runner(request)
        if runner is not None:
            _require_policy(runner, self.store.home, request)
            receipt = runner.submit(self.store, request, work)
        else:
            receipt = self._call_verifier(request, work)
        self._same_work(request)
        # CCv2 identifies a capsule by its release. Dispatch verified the declaration's id at that digest.
        for field in ('release', 'capability'):
            if receipt.get(field) != verifier[field]:
                raise ExecutionError(f'Verifier {cc} receipt {field}: expected {verifier[field]}, found {receipt.get(field)}')
        outputs = receipt.get('outputs') or {}
        checks = []
        for row in outputs.get('checks') or []:
            if isinstance(row, dict):
                check = {k: row.get(k) for k in ('name', 'status', 'stage', 'detail')}
                if 'missing_tool' in row:
                    check['missing_tool'] = row['missing_tool']
                checks.append(check)
        result = dict(cc=verifier['cc'], capability=verifier['capability'], release=verifier['release'],
                      call=receipt.get('call'), state=receipt.get('state'), checks=checks)
        if 'capped_attempt_id' in receipt:
            result['capped_attempt_id'] = receipt['capped_attempt_id']
        try:
            passed, reached, reason = assess(receipt, request['entry'].get('stage'))
        except ExecutionError as exc:
            return dict(result, error=True, passed=False, stage_reached=None, reason=str(exc))
        result.update(passed=passed, stage_reached=reached, reason=reason)
        if (passed or request.get('runtime_check_revision')) and request['entry'].get('seal'):
            port = request['entry']['seal']
            payload = outputs.get(port)
            if not isinstance(payload, dict) and passed:
                result.update(passed=False, reason=f'Verifier did not return a JSON object at {port}')
            elif isinstance(payload, dict):
                data = json.dumps(payload, sort_keys=True, indent=2, allow_nan=False).encode() + b'\n'
                artifact_id = f'node-check-{request["key"][:24]}-{port}'
                self.store.put_artifact(request['task_id'], artifact_id, data, 'application/json', None)
                result['sealed_artifact'] = artifact_id
        return result

    def _call_verifier(self, request, work, approved_inputs=None):
        from jiuwenswarm.ccv2.ccv2 import Host
        verifier = request['verifier']
        from .extensions import task_hooks
        task = self.store.get_task(request['task_id'])
        for hook, config in task_hooks('verifier_call', task):
            hook(getattr(self.store, '_store', self.store), task, config, request)
        if (verifier['cc'], verifier['capability']) == ('engine.gpu_kernel_lab', 'verify_candidate'):
            task = self.store.get_task(request['task_id'])
            checkpoint = (task.get('constraints') or {}).get('dispatch_checkpoint')
            if checkpoint:
                node = self._node(task['task_id'], request['node_id'])
                current = self._candidate_inputs(task, node, checkpoint, request['refs'])
                if current != request['verifier_inputs']:
                    raise CheckError('The checked trace, patch or fixture receipt changed after this request was prepared')
        host = Host(self.store.home / 'ccstore')
        declaration, _ = host.release(verifier['release'])
        capability = declaration['capabilities'][verifier['capability']]
        takes = capability['takes']
        inputs = dict(request['verifier_inputs'] if approved_inputs is None else approved_inputs)
        if 'checkout' in takes:
            inputs['checkout'] = request['checkout']
        # Uncommitted work is already in the checkout: the verifier reads it there. A patch
        # file is checked against the checkout it applies to.
        if 'diff_path' in takes and not request['working']:
            inputs['diff_path'] = str(Path(work) / 'patch.diff')
        key_prefix = 'node-check-capped-' if approved_inputs is not None else 'node-check-'
        call_key = f'{key_prefix}{request["key"]}-{request["request_seq"]}'
        return host.call(verifier['release'], verifier['capability'], inputs, key=call_key,
                         grants=sorted(set(VERIFIER_GRANTS) & set(capability['changes'])),
                         timeout=float(os.environ.get('FACTORY_VERIFY_TIMEOUT', 900)))

    def _advisory_review(self, request, diff, verifier):
        """The review of an advisory output: run and recorded like any review, marked advisory, and never raised."""
        empty = dict(verdict=None, summary='', findings=[], reviewer=request['reviewer'], passed=False, advisory=True,
                     error=True)
        if request['reviewer'] is None:
            return dict(empty, reason='no reviewer is configured; the review did not run'), []
        try:
            review, artifacts = self._review(request, diff, verifier)
        except Exception as exc:  # noqa: BLE001 - an advisory review never blocks the check, whatever goes wrong
            return dict(empty, reason=f'the review could not run: {type(exc).__name__}: {str(exc)[:300]}'), []
        return dict(review, advisory=True), artifacts

    def _review(self, request, diff, verifier):
        task = self.store.get_task(request['task_id'])
        from .taskgraph import plan_get
        node = next(n for n in plan_get(self.store, request['task_id'])['nodes'] if n['node_id'] == request['node_id'])
        entry = request['entry']
        step = {k: node.get(k) for k in ('node_id', 'kind', 'title', 'capability', 'engine_slice', 'node_contract') if node.get(k)}
        step['output'] = entry['name']
        contract_node = None
        if node.get('node_contract'):
            from .node_contract import for_task
            from .scheduler import effective_contract
            try:  # the final node contract when the scheduler finalized a preliminary one
                contract_node = effective_contract(getattr(self.store, '_store', self.store), request['task_id'],
                                                   node, for_task(task))[0]
            except (ValueError, OSError):
                contract_node = None
        if contract_node:
            step['objective'] = contract_node['objective']
            step['requirement_ids'] = contract_node.get('requirement_ids', [])
        ccs = [_split(entry['verifier'])[0]] if entry.get('verifier') else []
        ccs += (contract_node or {}).get('work', {}).get('bound_ccs', [])
        ccs += (contract_node or {}).get('work', {}).get('helpful_ccs', [])
        if not ccs and node.get('capability'):
            ccs = [_split(node['capability'])[0]]
        from jiuwenswarm.ccv2.ccv2 import Host
        from .final_binding import binding_record
        releases = {}
        if request.get('binding') is not None:
            binding = binding_record(self.store, request['task_id'], node['node_id'], request['binding'])
            if binding is None:
                raise ExecutionError(f'No recorded dispatch binding {request["binding"]} for review')
            releases = binding['releases']
        materials = {}
        for cc_id in dict.fromkeys(ccs):
            if cc_id in releases:
                declaration, folder = Host(self.store.home / 'ccstore').release(releases[cc_id]['release'])
            elif verifier and cc_id == verifier['cc']:
                declaration, folder = Host(self.store.home / 'ccstore').release(verifier['release'])
            else:
                try:
                    folder = capsule_folder(cc_id, self.ccs_roots)
                except CheckError:
                    continue
                declaration = yaml.safe_load((folder / 'cc.yaml').read_text(encoding='utf-8'))
            found = _materials(folder, declaration, REVIEW_MATERIALS)
            if found:  # the first capsule with a method is the one the change follows
                materials = {f'{cc_id} {k}': v for k, v in found.items()}
                break
        text = diff.decode('utf-8', errors='replace')
        packet = dict(objective=task['objective'], step=step, criteria=entry.get('criteria', []),
                      subject='records' if request['kind'] == 'evidence' else 'diff',
                      materials=materials, diff=text[:MAX_DIFF], diff_truncated=len(text) > MAX_DIFF,
                      verifier=None if verifier is None else {k: verifier[k] for k in ('cc', 'passed', 'stage_reached', 'checks')})
        prompt = review_prompt(packet)
        reviewer = self.reviewer
        if reviewer is None or reviewer.identity != request['reviewer']:
            raise ExecutionError('the configured reviewer changed after the check was requested')
        key = request['key'][:24]
        packet_artifact = self.store.put_artifact(request['task_id'], f'node-check-{key}-review-packet', prompt.encode(),
                                                  'text/markdown', None)['artifact_id']
        reply = reviewer(prompt)
        reply_artifact = self.store.put_artifact(request['task_id'], f'node-check-{key}-review-reply-{_sha(reply.encode())[:12]}',
                                                 reply.encode(), 'text/plain', None)['artifact_id']
        try:
            review = parse_review(reply)
            passed, reason = review_passes(review)
        except CheckError as exc:
            review, passed, reason = dict(verdict=None, summary='', findings=[]), False, str(exc)
        coverage = 'partial' if packet['diff_truncated'] else 'complete'
        if passed and packet['diff_truncated']:
            # A blocking pass needs the whole subject; the reviewer saw only the first page of it.
            passed = False
            reason = (f'the reviewer saw only the first {MAX_DIFF} of {len(text)} characters of the subject; '
                      'a pass on a partial view is withheld')
        return dict(review, reviewer=reviewer.identity, passed=passed, reason=reason, packet_sha256=_sha(prompt.encode()),
                    packet_artifact=packet_artifact, reply_artifact=reply_artifact, diff_truncated=packet['diff_truncated'],
                    coverage=coverage, materials=sorted(materials),
                    context=('objective, step, criteria, capsule method materials, verifier checks and '
                             + ('the cited records' if request['kind'] == 'evidence' else 'diff') + ' only')), \
            [packet_artifact, reply_artifact]

    # -- host-checked outputs ------------------------------------------------------------
    def host_check(self, task, node, entry, refs, context=None):
        task_id, node_id = task['task_id'], node['node_id']
        context = context or dict(generation=generation_of(node, None), binding=None)
        values = dict(format=FORMAT, node_id=node_id, output=entry['name'], kind=entry['kind'], entry=entry,
                      key=_sha(dict(node=node_id, entry=entry, refs=refs)), state='finished', passed=False, outcome='fail',
                      refs=refs, found={}, seconds={}, started=time.time(), generation=context['generation'],
                      binding=context['binding'], decided_by='host')
        values['request_seq'] = self._request(task_id, node_id, entry['name'], values)
        try:
            check = {'source_bundle': self._source_bundles, 'image': self._image,
                     'lab_request': self._lab_request, 'evidence': self._linked_evidence,
                     'release': self._release}[entry['kind']]
            from .extensions import NOT_HANDLED, task_hooks
            found = NOT_HANDLED
            for hook, config in task_hooks('host_check', task):
                found = hook(self.store, task, config, node, entry, refs)
                if found is not NOT_HANDLED:
                    values['decided_by'] = 'host_hook'
                    break
            values['found'] = check(task, node, refs) if found is NOT_HANDLED else found
            for hook, config in task_hooks('host_artifacts', task):
                values['found']['artifacts'].extend(hook(self.store, task, config, entry, refs))
            values.update(passed=True, outcome='pass', reason='passed')
        except (CheckError, ValueError, OSError, NotFound) as exc:
            values['reason'] = str(exc)
        artifacts = [a for a in values['found'].get('artifacts', [])] if isinstance(values['found'], dict) else []
        return self._close(task_id, node_id, values, artifacts)

    def _source_bundles(self, task, node, refs):
        from .lab_build import MEDIA_TYPE, read_bundle
        from .store import NotFound
        ids = refs.get('artifact_ids') if isinstance(refs, dict) else None
        if not isinstance(ids, list) or not ids:
            raise CheckError('refs.artifact_ids must list the stored source bundles (from lab_manager.source_bundle)')
        bundles = []
        for artifact_id in ids:
            try:
                record = self.store._get('artifacts', task['task_id'], artifact_id)
            except NotFound:
                raise CheckError(f'no artifact {artifact_id} in this task') from None
            if record['media_type'] != MEDIA_TYPE:
                raise CheckError(f'{artifact_id} is not a lab source bundle')
            self.store.read_artifact(task['task_id'], artifact_id)  # digest recomputed against the record
            source = read_bundle(self.store.home / record['location'])
            bundles.append(dict(artifact_id=artifact_id, sha256=record['sha256'], recipe=source['recipe'],
                                base_commit=source['source']['base_commit'], head_tree=source['source']['head_tree']))
        return dict(bundles=bundles, artifacts=list(ids))

    def _image(self, task, node, refs):
        from .store import NotFound
        attempt_id = refs.get('build_attempt_id') if isinstance(refs, dict) else None
        image = refs.get('image_id') if isinstance(refs, dict) else None
        if not attempt_id or not image:
            raise CheckError('refs needs build_attempt_id and image_id')
        try:
            build = self.store._get('attempts', task['task_id'], attempt_id)
        except NotFound:
            raise CheckError(f'no attempt {attempt_id} in this task') from None
        if build['kind'] != 'build' or build['state'] != 'succeeded':
            raise CheckError(f'{attempt_id} is not a successful build (kind {build["kind"]}, state {build["state"]})')
        producer = (build.get('request') or {}).get('node_id')
        reused = None
        if (producer or node.get('node_contract')) and producer != node['node_id']:
            # Build provenance: the image is this node's own build, or (built once, shared) the build of an upstream
            # node it depends on, recorded as a reuse. A sibling's or unrelated build never counts.
            from .taskgraph import _descendants, plan_get
            nodes = {n['node_id']: n for n in plan_get(self.store, task['task_id'])['nodes']}
            if not producer or producer not in nodes or node['node_id'] not in _descendants(nodes, producer):
                raise CheckError(f'{attempt_id} was submitted for node {producer or "(none)"}, not {node["node_id"]} '
                                 'or a node it depends on')
            reused = producer
        receipt = json.loads(self.store.artifact_bytes(task['task_id'], attempt_id + ':receipt'))
        if receipt.get('image_id') != image:
            raise CheckError(f'the build receipt names image {receipt.get("image_id")}, not {image}')
        return dict(build_attempt_id=attempt_id, image_id=image, artifacts=[attempt_id + ':receipt'],
                    **({'reused_build_of': reused} if reused else {}))

    def _lab_request(self, task, node, refs):
        from .store import NotFound
        request_id = refs.get('request_id') if isinstance(refs, dict) else None
        if not request_id:
            raise CheckError('refs.request_id must name the lab request sent from this node')
        try:
            sent = self.store._get('observations', task['task_id'], request_id + ':request')
        except NotFound:
            raise CheckError(f'no lab request {request_id} in this task') from None
        package = json.loads(self.store.artifact_bytes(task['task_id'], 'lab-package:' + sent['values']['package_id']))
        if package['origin'].get('node_id') != node['node_id']:
            raise CheckError(f'lab request {request_id} was composed for node {package["origin"].get("node_id")}, not {node["node_id"]}')
        pinned = (task.get('constraints') or {}).get('contract_sha256')
        package_digest = package['contract']['sha256']
        if pinned and package_digest != pinned:
            raise CheckError('The lab request was sealed under a stale contract')
        lab_task = package['lab_task']
        tested = dict(arm={a for test in lab_task['tests'] for a in test['arms']},
                      check={test['check'] for test in lab_task['tests'] if test.get('check')},
                      metric={m for test in lab_task['tests'] for m in test.get('measure', [])})
        missing = []
        if node.get('node_contract'):
            from .contract import load_for_task
            from .contract_v2 import arm_ids, check_ids, metric_ids
            from .node_contract import for_task
            from .scheduler import effective_contract
            contract_node = effective_contract(getattr(self.store, '_store', self.store), task['task_id'],
                                               node, for_task(task))[0] or {}
            contract = load_for_task(task, task['contract_id'])
            kinds = {**{a: 'arm' for a in arm_ids(contract)}, **{c: 'check' for c in check_ids(contract)},
                     **{m: 'metric' for m in metric_ids(contract)}}
            # Each requirement counts only as what it is: an arm must be tested, a check run, a metric measured.
            missing = sorted(r for r in contract_node.get('requirement_ids', []) if r not in tested.get(kinds.get(r), set()))
        if missing:
            raise CheckError('the lab task does not test ' + ', '.join(missing))
        return dict(request_id=request_id, package_id=sent['values']['package_id'], contract_sha256=package_digest,
                    tests=[t['id'] for t in lab_task['tests']],
                    artifacts=['lab-package:' + sent['values']['package_id']])

    def _evidence(self, task, node, refs):
        ids = refs.get('evidence_ids') if isinstance(refs, dict) else None
        if not isinstance(ids, list) or not ids:
            raise CheckError('refs.evidence_ids must list the records this output consists of')
        self.store.validate_evidence(task['task_id'], ids)
        return dict(evidence_ids=ids)

    def _linked_evidence(self, task, node, refs):
        """A host-judged evidence output: the records exist and, for a contracted node, each belongs to this node
        (an observation or attempt naming it, or an artifact one of its attempts produced). A record that merely
        exists in the task is not this node's output."""
        found = self._evidence(task, node, refs)
        if not node.get('node_contract'):
            return found
        task_id, node_id = task['task_id'], node['node_id']
        host = getattr(self.store, '_store', self.store)

        def attempt_of_node(attempt_id):
            try:
                return (host._get('attempts', task_id, attempt_id).get('request') or {}).get('node_id') == node_id
            except NotFound:
                return False
        unlinked = []
        for ref in found['evidence_ids']:
            record = self.store.read(task_id, ref)
            if 'obs_id' in record:
                values = record.get('values') or {}
                linked = values.get('node_id') == node_id or (isinstance(values.get('attempt_id'), str)
                                                              and attempt_of_node(values['attempt_id']))
            elif 'attempt_id' in record:
                linked = (record.get('request') or {}).get('node_id') == node_id
            elif 'artifact_id' in record:
                linked = bool(record.get('producer_attempt')) and attempt_of_node(record['producer_attempt'])
            else:
                linked = False
            if not linked:
                unlinked.append(ref)
        if unlinked:
            raise CheckError(f'evidence {", ".join(unlinked)} is not linked to node {node_id} (no record names the node '
                             'or one of its attempts); cite the records this node produced')
        return found

    def _runtime_measurement(self, task_id, node, refs):
        host = getattr(self.store, '_store', self.store)
        delivery = accepted_delivery(host, task_id, node)
        if runtime_evidence_source(host.get_task(task_id)) == 'lab_report':
            return self._lab_report_measurement(task_id, node, delivery, refs)
        request_id = delivery['found']['request_id']
        ids = (refs or {}).get('evidence_ids') or []
        post_load = host.get_task(task_id)['constraints'].get('runtime_check_revision')
        if post_load and post_load['measurement']['observation_id'] not in ids:
            raise CheckError('Runtime scoring needs the original host capped_run observation')
        matched = []
        for evidence_id in ids:
            record = self.store.read(task_id, evidence_id)
            values = record.get('values') or {}
            request = values.get('request') or {}
            if (record.get('kind') == 'capped_run' and values.get('node_id') == node['node_id']
                    and values.get('outcome') == 'ok' and request.get('request_id') == request_id
                    and request.get('package_id') == delivery['found']['package_id']
                    and isinstance(values.get('result'), dict)):
                attempt = host._get('attempts', task_id, values['attempt_id'])
                if post_load and (evidence_id != post_load['measurement']['observation_id']
                                  or attempt['attempt_id'] != post_load['measurement']['attempt_id']):
                    continue
                if (attempt.get('kind') == 'model_run' and attempt.get('state') == 'succeeded'
                        and attempt.get('request', {}).get('node_id') == node['node_id']):
                    matched.append(values['result'])
        if len(matched) != 1:
            raise CheckError('Runtime verification needs one successful host measurement of the accepted lab request')
        return matched[0]

    def _lab_report_measurement(self, task_id, node, delivery, refs):
        """The runtime stage from the lab manager's validated report of the accepted delivery: no model load here.

        Reads (read-only) the host ``lab_report`` observation ``<request_id>:report`` that ``LabManager.report``
        records: values.valid, request_id, package_id, contract_sha256, outcome, checks, results, not_run. It must
        answer the accepted delivery (request, package, pinned contract), be valid and completed, give a passing
        verdict for every check of the delivered lab task, and the delivered package's image subjects must carry
        the image the accepted factory stage sealed."""
        host = getattr(self.store, '_store', self.store)
        found = delivery['found']
        request_id = found['request_id']
        ids = (refs or {}).get('evidence_ids') or []
        reports = []
        for evidence_id in ids:
            record = self.store.read(task_id, evidence_id)
            if record.get('kind') == 'lab_report' and record.get('obs_id') == f'{request_id}:report':
                reports.append(record)
        if len(reports) != 1:
            raise CheckError(f'Runtime verification needs the lab manager report {request_id}:report of the accepted '
                             'delivery in refs.evidence_ids')
        values = reports[0]['values']
        if not values.get('valid'):
            raise CheckError('The lab manager rejected this report: ' + '; '.join(values.get('problems') or [])[:400])
        expected = (request_id, found['package_id'], found['contract_sha256'])
        if (values.get('request_id'), values.get('package_id'), values.get('contract_sha256')) != expected:
            raise CheckError('The lab report does not answer the accepted delivery (request, package or contract)')
        pinned = (host.get_task(task_id).get('constraints') or {}).get('contract_sha256')
        if pinned and values.get('contract_sha256') != pinned:
            raise CheckError('The lab report answers a stale contract')
        if values.get('outcome') != 'completed':
            raise CheckError(f'The lab report outcome is {values.get("outcome")}; release needs a completed report')
        package = json.loads(self.store.artifact_bytes(task_id, 'lab-package:' + found['package_id']))
        lab_task = package['lab_task']
        verdicts = {(row.get('test_id'), row.get('check')): row.get('verdict') for row in values.get('checks') or []}
        failing = [f"{test['id']}/{test['check']}" for test in lab_task['tests'] if test.get('check')
                   and verdicts.get((test['id'], test['check'])) != 'pass']
        if failing:
            raise CheckError('The lab report has no passing verdict for ' + ', '.join(failing))
        document, _ = _staged_document(host.get_task(task_id))
        deliver_id = next(item['node_id'] for item in document['nodes'] if item['kind'] == 'deliver')
        delivery_node = _predecessor(host, task_id, node, deliver_id)
        _, factory = accepted_stage(host, task_id, delivery_node, 'factory_stage')
        sealed = (factory.get('verifier') or {}).get('sealed_artifact')
        image = json.loads(self.store.artifact_bytes(task_id, sealed)).get('image_id') if sealed else None
        images = {(s.get('identity') or {}).get('id') for s in lab_task.get('subjects', {}).values()
                  if s.get('kind') == 'container_image'}
        if images and images != {image}:
            raise CheckError('The delivered package carries another image than the accepted factory stage sealed')
        return dict(source='lab_report', report_id=reports[0]['obs_id'], request_id=request_id,
                    package_id=found['package_id'], outcome=values['outcome'], results=values.get('results') or [],
                    checks=values.get('checks') or [], not_run=values.get('not_run') or [])

    def _release(self, task, node, refs):
        host = getattr(self.store, '_store', self.store)
        document, staged = _staged_document(task)
        if not staged or node.get('node_contract') != staged['release_gate']:
            raise CheckError('Only the contracted staged release gate can produce a release')
        task_id = task['task_id']
        runtime, measured = accepted_stage(host, task_id, node, 'runtime_stage')
        delivery = accepted_delivery(host, task_id, runtime)
        delivery_id = next(item['node_id'] for item in document['nodes'] if item['kind'] == 'deliver')
        delivery_node = _predecessor(host, task_id, runtime, delivery_id)
        _, factory = accepted_stage(host, task_id, delivery_node, 'factory_stage')
        if (refs or {}).get('runtime_check_id') != measured['obs_id']:
            raise CheckError('refs.runtime_check_id must name the accepted runtime-stage check')
        self._runtime_measurement(task_id, runtime, measured['refs'])
        post_load = task['constraints'].get('runtime_check_revision')
        scoring = {}
        runtime_artifacts = []
        if post_load:
            sealed = (measured.get('verifier') or {}).get('sealed_artifact')
            if measured.get('runtime_check_revision') != post_load or not sealed:
                raise CheckError('Release requires the current owner-amended runtime verdict')
            scoring = dict(runtime_check_revision=post_load, runtime_verdict_artifact=sealed,
                           contract_sha256=task['constraints']['contract_sha256'])
            runtime_artifacts.append(sealed)
        return dict(factory_check_id=factory['obs_id'], delivery_check_id=delivery['obs_id'],
                    runtime_check_id=measured['obs_id'], request_id=delivery['found']['request_id'],
                    package_id=delivery['found']['package_id'],
                    artifacts=delivery['source_artifacts'] + factory['source_artifacts'] + runtime_artifacts, **scoring)

    def status(self, task_id, node_id):
        task = self.store.get_task(task_id)
        from .taskgraph import plan_get
        node = next((n for n in plan_get(self.store, task_id)['nodes'] if n['node_id'] == node_id), None)
        if node is None:
            raise CheckError(f'No node {node_id}')
        spec = effective_spec(task, node)
        running = [json.loads((p / 'request.json').read_text()) for p in self._root().glob('*')
                   if (p / 'running').exists() and (p / 'request.json').exists()]
        running = [r for r in running if r['task_id'] == task_id and r['node_id'] == node_id]
        outputs = {}
        for entry in outputs_of(spec) if spec else []:
            checks = checks_for(self.store, task_id, node_id, entry['name'])
            outputs[entry['name']] = dict(kind=entry['kind'], required=entry.get('required', True),
                                          **({'review': entry['review']} if entry.get('review') else {}),
                                          latest=self._result(checks[-1]) if checks else None, count=len(checks),
                                          running=[r['key'][:32] for r in running if r.get('output') == entry['name']])
        return dict(node_id=node_id, state=node['state'], outputs=outputs, done_blocked_by=pending(self.store, task, node))

    @staticmethod
    def _result(row, cached=False):
        keep = ('obs_id', 'node_id', 'output', 'kind', 'state', 'passed', 'reason', 'verifier', 'review', 'found',
                'runtime_check_revision', 'outcome', 'failure', 'request_seq', 'generation', 'binding', 'inputs_sha256',
                'seconds', 'diff_sha256')
        return {k: row[k] for k in keep if k in row} | ({'cached': True} if cached else {}) | {'check_id': row.get('key', '')[:32]}


def runtime_evidence_source(task):
    """Where the staged runtime stage reads its measurement: 'lab_report' (the lab manager's validated report of
    the accepted delivery; no model load in the factory) or 'capped_run' (a host capped run, the earlier path).
    Selected by the contract's ``staged_release.runtime_evidence`` or the task constraint ``runtime_evidence``."""
    _, staged = _staged_document(task)
    chosen = (staged or {}).get('runtime_evidence') or (task.get('constraints') or {}).get('runtime_evidence')
    return 'lab_report' if chosen == 'lab_report' else 'capped_run'


def dispatch(store, task_id, operation, inputs):
    from .api import fields
    from .store import ScopeDenied
    host = store
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
        host = store._store
    checks = NodeChecks(host)
    if operation == 'start':
        fields(inputs, {'node_id', 'output', 'checkout', 'diff_path', 'verifier_inputs', 'refs'}, {'node_id'})
        from .taskgraph import dispatch_precondition
        dispatch_precondition(host, task_id, inputs['node_id'])
        if host is not store:  # an agent: what it asks to check must be in its workspace
            roots = [Path(v).expanduser().resolve() for v in (os.environ.get('FACTORY_WORKSPACE'),) if v]
            for path in filter(None, [inputs.get('checkout'), inputs.get('diff_path')]):
                if not roots or not any(Path(path).expanduser().resolve().is_relative_to(r) for r in roots):
                    raise ScopeDenied('A checkout or diff to check must be inside the agent workspace')
        return checks.start(task_id, **inputs)
    if operation == 'status':
        fields(inputs, {'node_id'}, {'node_id'})
        return checks.status(task_id, inputs['node_id'])
    raise ValueError('Unknown node_check capability')


def main(argv=None):
    import argparse
    from .store import Store
    parser = argparse.ArgumentParser(description='Run a prepared node check (started by node_check.start).')
    sub = parser.add_subparsers(dest='command', required=True)
    work = sub.add_parser('work')
    work.add_argument('directory')
    args = parser.parse_args(argv)
    from .controller import factory_home
    row = NodeChecks(Store(factory_home())).work(args.directory)
    print(json.dumps(NodeChecks._result(row)))


if __name__ == '__main__':
    main()
