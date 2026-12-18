"""History of managed wave attempts. Receipts are descriptive, never recovery instructions."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
import uuid

from .contract import atomic_json
from .redact import sanitize


STAGES = ('setup', 'source', 'intent', 'planner', 'factory', 'lab', 'worker')
_REMEDIES = {
    'source_clone_failed': 'Source clone failed. Check access to the pinned revision and source mirror.',
    'invalid_path_input': 'Setup received a list where a single path was required. Check the wave inputs.',
    'intent_failed': 'Intent compilation failed. Check the target and input requirements.',
    'intent_rejected': 'Intent was rejected. Check the submitted requirements.',
    'intent_clarification_required': 'Intent Compiler required clarification: prompt wording or selected quant/pack conflicts with the target profile. Align prompt with the selected Model/Quant (or leave Advanced Quant on Auto) and retry.',
    'intent_ontology_not_ready': 'Intent Compiler target spec or ontology is not ready on this worker. Check the target profile and workspace ontology directory.',
    'planner_rejected': 'Planner rejected the plan. Check the graph requirements and delivery budget.',
    'planner_failed': 'Planning failed. Check the retained Planner status and proof setup.',
    'planner_java_unavailable': 'Check the worker Java runtime and FACTORY_JAVA.',
    'planner_tlc_unavailable': 'Check FACTORY_TLA2TOOLS and the worker temporary directory.',
    'model_endpoint_unavailable': 'Configure FACTORY_AGENT_OPENAI_BASE_URL for the worker.',
    'reviewer_model_unavailable': 'Configure FACTORY_REVIEW_MODEL and FACTORY_REVIEW_OPENAI_BASE_URL for the shared Factory reviewer.',
    'model_bridge_quota_depleted': 'Model bridge reported quota depletion or TURN_FAILED. Replenish credits or switch the active model route.',
    'model_api_bad_request': 'Model endpoint rejected the request (HTTP 400). Verify the configured model name and context size match the active OpenAI-compatible server.',
    'model_api_auth_failed': 'Model endpoint rejected authentication (HTTP 401/403). Check FACTORY_AGENT_API_KEY / API key file.',
    'model_api_unreachable': 'Model endpoint could not be reached or timed out (HTTP 502/503/504 or connection error). Verify the model server is running and reachable.',
    'model_file_missing': 'Pinned GGUF model file is missing on the worker. Check FACTORY_BLUEZONE_MODEL or register a local GGUF.',
    'stock_binary_missing': 'Stock inference binary is missing on the worker. Check FACTORY_BLUEZONE_STOCK_BINARY.',
    'gpu_lock_unavailable': 'Worker GPU lock is busy or FACTORY_GPU_LOCK_DIR is not provisioned. Wait for active GPU runs to finish or provision locks.',
    'lab_mailbox_unavailable': 'Lab mailbox could not be reached. Check FACTORY_LAB_MAILBOX and Lab Manager status.',
    'iteration_exhausted': 'Scheduler stopped with iteration_exhausted. Check the paused node and its budget.',
    'scheduler_replan': 'Scheduler paused for replanning. Review the revised plan and source scope before retrying.',
    'model_bridge_unavailable': 'The model request failed. Check model availability before retrying.',
    'report_mismatch': 'Lab report does not match the submitted campaign',
    'worker_exited': 'The worker stopped without a wave result. Check the last recorded stage.',
    'worker_timeout': 'The worker exceeded its execution budget. Check the last recorded stage.',
    'invalid_result': 'Wave evidence could not be verified. Check the request, result and leaderboard.',
    'superseded': 'A different attempt now owns this wave.',
    'history_unavailable': 'Campaign history could not be saved. Check storage and permissions.',
}


def diagnostic(code, stage, exit_code=None):
    """Use a fixed vocabulary even for messages read back from an external worker."""
    row = dict(stage=stage if stage in STAGES else 'worker', error_id=code,
               reason=_REMEDIES.get(code, 'Unclassified wave error. Use the attempt and error IDs to investigate.'))
    if type(exit_code) is int and -255 <= exit_code <= 255:
        row['exit_code'] = exit_code
    return row


def model_bridge_failed(error) -> bool:
    text = error.lower() if isinstance(error, str) else ''
    return any(marker in text for marker in (
        'model bridge retries exhausted', 'model bridge unavailable after', 'model_transport_failed',
    ))


def failure_details(error: str, *, stage='worker', exit_code=None) -> dict:
    """Classify legacy worker errors without copying exception text, argv or paths."""
    text = str(error).lower()
    if text == _REMEDIES['report_mismatch'].lower():
        return diagnostic('report_mismatch', 'lab')
    if text.startswith('scheduler did not settle ') and 'iteration_exhausted' in text:
        return diagnostic('iteration_exhausted', 'factory')
    if text.startswith('scheduler did not settle ') and re.search(r': replan (?:request )?[0-9a-f]{32}:', text):
        return diagnostic('scheduler_replan', 'factory')
    if model_bridge_failed(text):
        return diagnostic('model_bridge_unavailable', 'factory' if text.startswith('scheduler did not settle ') else stage)
    if 'clone' in text and ('git' in text or 'source' in text):
        code = re.search(r'(?:exit(?:ed)?(?: (?:code|status))?|returned non-zero exit status|returncode)\s*[=:]?\s*(\d{1,3})\b', text)
        return diagnostic('source_clone_failed', 'source', int(code[1]) if code else exit_code)
    if 'list' in text and ('pathlike' in text or 'expected a path' in text):
        return diagnostic('invalid_path_input', 'setup')
    for setting, code in (('factory_tla2tools', 'planner_tlc_unavailable'), ('factory_java', 'planner_java_unavailable'),
                          ('factory_agent_openai_base_url', 'model_endpoint_unavailable'),
                          ('factory_review_model', 'reviewer_model_unavailable'),
                          ('factory_review_openai_base_url', 'reviewer_model_unavailable'),
                          ('factory_bluezone_model', 'model_file_missing'),
                          ('factory_bluezone_stock_binary', 'stock_binary_missing'),
                          ('factory_gpu_lock_dir', 'gpu_lock_unavailable'),
                          ('factory_lab_mailbox', 'lab_mailbox_unavailable')):
        if setting in text:
            return diagnostic(code, 'planner' if stage == 'planner' else 'setup')
    if 'clarification_required' in text or 'clarification is required' in text or 'mismatches target' in text:
        return diagnostic('intent_clarification_required', 'intent', exit_code)
    if 'ontology not ready' in text or 'not found in workspace' in text:
        return diagnostic('intent_ontology_not_ready', 'intent', exit_code)
    if 'no staged local gguf' in text:
        return diagnostic('model_file_missing', 'setup', exit_code)
    if 'already reserved' in text or 'provisioned lock' in text:
        return diagnostic('gpu_lock_unavailable', 'setup', exit_code)
    if 'turn_failed' in text or 'quota' in text or 'insufficient_quota' in text or 'credit' in text:
        return diagnostic('model_bridge_quota_depleted', stage if stage in STAGES else 'worker', exit_code)
    if ('badrequesterror' in text or 'error code: 400' in text or 'invalid_completion_request' in text
            or 'exceeds the available context size' in text or 'context_length_exceeded' in text):
        return diagnostic('model_api_bad_request', stage if stage in STAGES else 'worker', exit_code)
    if 'authenticationerror' in text or 'error code: 401' in text or 'error code: 403' in text:
        return diagnostic('model_api_auth_failed', stage if stage in STAGES else 'worker', exit_code)
    if ('apiconnectionerror' in text or 'apitimeouterror' in text or 'readtimeout' in text
            or 'connecterror' in text or 'error code: 502' in text or 'error code: 503' in text
            or 'error code: 504' in text or 'bad gateway' in text):
        return diagnostic('model_api_unreachable', stage if stage in STAGES else 'worker', exit_code)
    if 'lab mailbox' in text or ('19225' in text and 'refused' in text):
        return diagnostic('lab_mailbox_unavailable', 'lab', exit_code)
    for name in ('planner', 'intent'):
        if text.startswith(name) or stage == name:
            if 'reject' in text or 'unrealizable_requirement' in text:
                return diagnostic(name + '_rejected', name)
            if 'fail' in text:
                return diagnostic(name + '_failed', name)
    identity = hashlib.sha256(str(error).encode('utf-8', errors='replace')).hexdigest()[:16]
    return diagnostic('unclassified-' + identity, stage, exit_code)


def _known(code):
    return isinstance(code, str) and (code in _REMEDIES or re.fullmatch('unclassified-[0-9a-f]{16}', code))


class WaveAttemptError(RuntimeError):
    """A safe worker diagnostic, including whether a terminal result was actually observed."""

    def __init__(self, details, status='failed'):
        super().__init__(details['reason'])
        self.details = dict(details, status=status, terminal=status == 'failed')


def exception_details(exc):
    if isinstance(exc, WaveAttemptError):
        return exc.details
    if isinstance(exc.__cause__, WaveAttemptError):
        return exc.__cause__.details
    # A launch or certification exception alone does not prove the worker's outcome.
    return dict(failure_details(str(exc), stage='setup'), status='incomplete', terminal=False)


def record_exception(campaign, exc, when):
    details = exception_details(exc)
    attempts = campaign.get('wave_attempts')
    if attempts and attempts[-1]['status'] == 'running':
        attempts[-1].update(details, finished_at=when)
    return details['reason']


def worker_failure(result, directory, code):
    from .gui_wave_archives import stage_evidence

    if not result:
        evidence = stage_evidence(directory)
        return WaveAttemptError({**diagnostic('worker_exited', evidence['stage'], code), **evidence}, 'abandoned')
    if result.get('status') != 'failed' or result.get('terminal', True) is not True:
        return WaveAttemptError(diagnostic('invalid_result', 'worker', code), 'incomplete')
    return WaveAttemptError(failed_result(result))


def failed_result(result):
    stage = result.get('stage', 'worker')
    if _known(result.get('error_id')):
        details = diagnostic(result['error_id'], stage, result.get('exit_code'))
    else:
        details = failure_details(result.get('error') or 'worker failed', stage=stage, exit_code=result.get('exit_code'))
    if stage in ('intent', 'planner') and result.get('stage_status') in ('running', 'succeeded', 'failed', 'rejected'):
        details['stage_status'] = result['stage_status']
    return details


def begin(campaign, iteration):
    """Allocate once before dispatch. Do not reuse an earlier attempt's winning or failed result."""
    attempts = campaign.setdefault('wave_attempts', [])
    for old in attempts:
        if old['iteration'] == iteration['iteration'] and old['status'] == 'running':
            old.update(diagnostic('superseded', old['stage']), status='superseded', finished_at=iteration['started_at'])
    row = dict(attempt_id='attempt-' + uuid.uuid4().hex, campaign_id=campaign['campaign_id'],
               wave_id=iteration['wave_id'], iteration=iteration['iteration'], started_at=iteration['started_at'],
               source='recorded', status='running', stage='setup', terminal=False)
    attempts.append(row)
    return row


class CampaignHistory:
    """Write only campaigns this controller created. A replaced ledger belongs to the new owner."""

    def __init__(self, root: Path, campaign_id: str):
        self.path = root / '.campaigns' / (campaign_id + '.json')
        self.last = None

    def save(self, campaign):
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise OSError('Invalid campaign history path')
        if self.last is None:
            if self.path.exists():
                raise FileExistsError('Campaign history already exists')
        elif self._version() != self.last:
            raise OSError('Campaign history changed externally')
        atomic_json(self.path, sanitize(campaign))
        self.last = self._version()

    def _version(self):
        info = self.path.stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def valid_time(value):
    return type(value) in (int, float) and 0 < value < 1e11 and math.isfinite(value)


def _recorded(campaign):
    """Rebuild public fields from a scoped record. Ignore malformed rows and arbitrary messages."""
    records = campaign.get('wave_attempts', [])
    if not isinstance(records, list):
        return
    seen = set()
    for row in records:
        if not isinstance(row, dict):
            continue
        aid, number = row.get('attempt_id'), row.get('iteration')
        status, stage = row.get('status'), row.get('stage')
        if (row.get('source') != 'recorded' or row.get('campaign_id') != campaign['campaign_id']
                or type(number) is not int or not 1 <= number <= campaign['iterations_k']
                or row.get('wave_id') != f"gui-wave-{campaign['campaign_id']}-iter{number}"
                or not isinstance(aid, str) or not re.fullmatch('attempt-[a-f0-9]{32}', aid) or aid in seen
                or stage not in STAGES or not valid_time(row.get('started_at'))
                or status not in ('running', 'awaiting_lifecycle', 'failed', 'completed', 'incomplete',
                                  'abandoned', 'superseded')
                or row.get('terminal') is not (status in ('failed', 'completed'))):
            continue
        seen.add(aid)
        public = {key: row[key] for key in ('campaign_id', 'wave_id', 'iteration', 'attempt_id', 'started_at',
                                             'status', 'stage', 'source', 'terminal')}
        if stage in ('intent', 'planner') and row.get('stage_status') in ('running', 'succeeded', 'failed', 'rejected'):
            public['stage_status'] = row['stage_status']
        if valid_time(row.get('finished_at')):
            public['finished_at'] = row['finished_at']
        if _known(row.get('error_id')):
            public.update(diagnostic(row['error_id'], stage, row.get('exit_code')))
        yield public


def with_history(root, campaign, *, managed=False):
    """Overlay archived evidence on a copy. This must not release, retry or advance the wave."""
    from .gui_wave_archives import archived_attempts, observe_start

    records = [observe_start(root, row, managed=managed) if row['status'] == 'running' else row
               for row in _recorded(campaign)]
    seen = {(row['wave_id'], row['attempt_id']) for row in records}
    archived = [row for row in archived_attempts(root, campaign) if (row['wave_id'], row['attempt_id']) not in seen]
    view = dict(campaign)
    if archived or records or 'wave_attempts' in campaign:
        view['wave_attempts'] = archived + records
    if not managed:
        # Older ledgers copied arbitrary worker exceptions to both of these fields.
        def public_error(message):
            return message if message in _REMEDIES.values() else failure_details(message)['reason']

        if view.get('error'):
            view['error'] = public_error(view['error'])
        # Preadmission ledgers can lack measurements and a note entirely.
        view['iterations'] = []
        for iteration in campaign.get('iterations', []):
            item = {'note': '', 'best_decode_tok_s': None, **iteration}
            if item.get('status') == 'failed' and item['note']:
                item['note'] = public_error(item['note'])
            view['iterations'].append(item)
    return view
