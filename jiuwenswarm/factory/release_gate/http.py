"""Credential-scoped release mode on the existing Tailnet Cockpit."""
from __future__ import annotations

from functools import partial
import hmac

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from .campaigns import ReleaseCampaigns
from .contract import ACTIVE, RELEASE, RUNS, GateError, campaign_id, release_read_path, validate_submission, wave_scope, workload
from .deployment import admission, check_window, deployment
from .evidence import release_receipt, rsi_decision


def _typed(error):
    return {'state': error.state, 'reason': error.reason}


def attach_release(app, *, controller, wave_root, dist, token, rsi_ops_dir):
    if not token:
        raise ValueError('Release Cockpit requires a dedicated credential')
    store = ReleaseCampaigns(wave_root)
    controller.release_campaigns = store
    journal = rsi_ops_dir / 'controller/journal.sqlite' if rsi_ops_dir else None
    try:
        boot = deployment(dist)
    except GateError:
        boot = None

    def identity(sha):
        campaign_id(sha)
        actual = deployment(dist)
        if actual != boot:
            raise GateError('pending', 'deployment_unverified')
        if actual['executor_sha'] != sha:
            raise GateError('pending', 'deployment_sha_mismatch')
        return {'m2_sha': sha, **actual, **workload()}

    def prepare(sha, payload):
        try:
            validate_submission(payload)
            actual = identity(sha)
            if store.path(sha).is_file():
                return actual
            if admission(sha, dist) != actual:
                raise GateError('pending', 'deployment_changed_during_admission')
            return actual
        except GateError as exc:
            raise HTTPException(409 if exc.state == 'pending' else 400, _typed(exc)) from None

    @app.middleware('http')
    async def release_auth(request, call_next):
        path = request.url.path
        if path == '/healthz':
            return await call_next(request)
        if not hmac.compare_digest(request.headers.get('x-bluezone-release-token', '').encode(), token):
            return JSONResponse({'state': 'pending', 'reason': 'release_auth_required'}, status_code=401)
        sha = request.headers.get('x-bluezone-release-sha', '')
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            try:
                cid = campaign_id(sha)
                if request.method != 'POST':
                    raise GateError('failed', 'release_route_forbidden')
                if path == RUNS:
                    request.state.prepare_release = partial(prepare, sha)
                elif path == f'{RUNS}/{cid}/stop-after-current':
                    record = store.read(sha)
                    if (record is None or record['status'] not in ACTIVE
                            or record['campaign_id'] != cid):
                        raise GateError('failed', 'release_campaign_not_owned')
                else:
                    raise GateError('failed', 'release_route_forbidden')
            except GateError as exc:
                return JSONResponse(_typed(exc), status_code=403)
        elif path.startswith('/api/') and not release_read_path(path, sha):
            return JSONResponse({'state': 'failed', 'reason': 'release_route_forbidden'}, status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get(RELEASE + '/{sha}/preflight')
    def preflight(sha: str, for_submission: bool = False):
        try:
            actual = identity(sha)
            if for_submission:
                check_window(sha)
            return {'state': 'ready', 'identity': actual}
        except GateError as exc:
            return JSONResponse(_typed(exc), status_code=409)

    @app.get(RELEASE + '/{sha}')
    def status(sha: str):
        result = {'m2_sha': sha}
        try:
            campaign = store.read(sha)
            if campaign is None:
                active = next((row for row in store.recent() if row['status'] in ACTIVE), None)
                return {'m2_sha': sha, 'state': 'pending', 'reason': 'awaiting_submission',
                        'active_campaign_id': active['campaign_id'] if active else None}
            result = {'m2_sha': sha, 'campaign_id': campaign['campaign_id'], 'campaign_status': campaign['status'],
                      'identity': campaign.get('release_gate')}
            state = campaign['status']
            if state in ACTIVE:
                return dict(result, state='running', reason=state)
            if state == 'stopped_gracefully':
                return dict(result, state='cancelled', reason='stopped_after_current')
            if state == 'failed':
                return dict(result, state='failed', reason=campaign.get('release_error', 'wave_failed'))
            if state != 'completed' or campaign['execution_mode'] != 'live' or campaign['completed_iterations'] != 1:
                raise GateError('failed', 'live_campaign_completion_missing')
            evidence = campaign.get('release_evidence')
            if not evidence:
                raise GateError('failed', 'release_evidence_missing')
            if evidence.get('identity') != result['identity'] or result['identity'] != identity(sha):
                raise GateError('pending', 'deployment_unverified')
            validate_submission(campaign)
            scope = wave_scope(result['identity'], campaign['campaign_id'])
            iterations = campaign['iterations']
            if (campaign['wave_id'] != scope['wave_id'] or len(iterations) != 1
                    or iterations[0]['status'] != 'completed'
                    or iterations[0]['iteration'] != scope['iteration'] or iterations[0]['wave_id'] != scope['wave_id']):
                raise GateError('failed', 'live_campaign_completion_missing')
            decision = rsi_decision(journal, evidence) if evidence.get('rsi_handoff_sha256') else None
            receipt = release_receipt(evidence, sha, rsi=decision)
            return dict(result, state=receipt['state'], reason=receipt['reason'], evidence=evidence, rsi=decision)
        except GateError as exc:
            return {**result, **_typed(exc)}
        except (KeyError, OSError, ValueError, TypeError):
            return {**result, 'state': 'failed', 'reason': 'invalid_release_evidence'}
