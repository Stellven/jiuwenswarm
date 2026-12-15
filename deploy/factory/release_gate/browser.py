"""Drive the deployed Cockpit through the same controls used by operators."""
from __future__ import annotations

from contextlib import suppress
import re
from time import monotonic, sleep
from urllib.parse import urlsplit

from jiuwenswarm.factory.release_gate.contract import (
    ACTIVE, CAP, RELEASE, RUNS, SHAPE, TARGET, GateError, campaign_id, prompt, release_read_path, validate_submission,
    wave_scope,
)
from jiuwenswarm.factory.release_gate.deployment import PIN_FIELDS, valid_frontend_build
from jiuwenswarm.factory.release_gate.evidence import release_receipt

REASONS = {
    'awaiting_submission', 'campaign_busy', 'campaign_identity_collision', 'campaign_interrupted',
    'candidate_admission_incomplete', 'candidate_cap_invalid', 'candidate_measurement_missing',
    'compiled_delivery_policy_mismatch',
    'compiled_model_pin_mismatch', 'planned_model_pin_mismatch',
    'deployment_changed_during_admission', 'deployment_sha_mismatch', 'deployment_unverified',
    'gpu_clearance_required', 'invalid_release_evidence', 'live_campaign_completion_missing',
    'managed_executor_unavailable', 'measured_model_pin_invalid', 'model_digest_mismatch',
    'model_identity_mismatch', 'model_pin_unavailable', 'release_auth_required',
    'release_campaign_not_owned', 'release_cockpit_unconfigured', 'release_evidence_missing', 'release_request_mismatch',
    'release_route_forbidden',
    'rsi_decision_missing', 'stopped_after_current', 'task_provenance_invalid', 'wave_failed', 'workload_pin_mismatch',
}


def _asset_path(path):
    if path == '/':
        return True
    if not re.fullmatch(r'/[A-Za-z0-9_./+-]+', path) or set(path[1:].split('/')) & {'', '.', '..'}:
        return False
    return (path.startswith(('/assets/', '/third-party/'))
            or re.fullmatch(r'/[A-Za-z0-9_.-]+\.(?:svg|png|jpe?g|webp|ico|icns)', path) is not None)


def configure_live_routes(context, origin, sha, token, *, authorize_post, allow_stop):
    from playwright.sync_api import Error

    stop_url = origin + f'{RUNS}/{campaign_id(sha)}/stop-after-current'

    def forward(route):
        request = route.request
        if not request.url.startswith(origin + '/'):
            route.abort()
            return
        if request.method == 'POST' and request.url == origin + RUNS:
            try:
                validate_submission(request.post_data_json)
                authorize_post()
            except (GateError, AttributeError, TypeError, ValueError):
                route.abort()
                return
        elif request.method in {'GET', 'HEAD'}:
            path = urlsplit(request.url).path
            if not (release_read_path(path, sha) or _asset_path(path)):
                route.abort()
                return
        elif not (request.method == 'POST' and request.url == stop_url and allow_stop()):
            route.abort()
            return
        headers = request.all_headers()
        headers.update({'x-bluezone-release-token': token, 'x-bluezone-release-sha': sha})
        # The scoped credential stays on the exact configured origin.
        response = route.fetch(headers=headers, max_redirects=0, max_retries=0, timeout=45_000)
        try:
            if 300 <= response.status < 400:
                route.abort()
            else:
                route.fulfill(response=response)
        finally:
            response.dispose()

    def scoped(route):
        try:
            forward(route)
        except (Error, OSError):
            # Playwright transport exceptions can expose request details.
            with suppress(Error):
                route.abort()

    context.route('**/*', scoped)
    context.route_web_socket('**/*', lambda websocket: websocket.close())


def _get(page, path):
    """Fetch release evidence from the authenticated browser's origin."""
    result = page.evaluate("""async path => {
        const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(48000) });
        return {status: response.status, payload: await response.json().catch(() => ({}))};
    }""", path)
    if result['status'] == 401:
        raise GateError('pending', 'release_auth_required')
    if result['status'] == 403:
        raise _error(result['payload'], 'release_route_forbidden')
    if result['status'] == 404:
        raise GateError('pending', 'release_cockpit_unconfigured')
    return result['payload']


def _error(body, fallback):
    reason = body.get('reason')
    state = body.get('state')
    return GateError(state if state in {'failed', 'pending', 'cancelled'} else 'failed',
                     reason if reason in REASONS else fallback)


def _open_launcher(page):
    page.get_by_test_id('factory-runs-open-run-launcher').click()


def _fill(page):
    from playwright.sync_api import expect

    field = page.get_by_test_id('factory-runs-wave-intake-prompt')
    field.fill(prompt())
    expect(field).to_have_value(prompt())
    page.get_by_test_id('wave-intake-profile').select_option(TARGET)
    page.get_by_test_id('wave-shape-input').fill('x'.join(str(SHAPE[axis]) for axis in 'CDR'))
    page.get_by_test_id('continuous-run-iterations-k').fill('1')
    page.get_by_test_id('continuous-run-deliveries-n').fill(str(CAP))
    page.get_by_test_id('factory-runs-continuous-run-carryover-checkbox').uncheck()
    page.get_by_test_id('factory-runs-wave-intake-starting-point').select_option('')


def _submit(page, origin, sha, identity, before_submit):
    from playwright.sync_api import expect

    button = page.get_by_test_id('factory-runs-continuous-run-submit')
    expect(button).to_be_enabled()
    before_submit()
    with page.expect_response(lambda res: res.url == origin + RUNS and res.request.method == 'POST',
                              timeout=50_000) as event:
        button.click()
    response = event.value
    validate_submission(response.request.post_data_json)
    body = response.json()
    if not response.ok:
        detail = body.get('detail')
        raise _error(detail if isinstance(detail, dict) else body, 'cockpit_submission_failed')
    if (body.get('campaign_id') != campaign_id(sha) or body.get('execution_mode') != 'live'
            or body.get('release_gate') != identity):
        raise GateError('failed', 'live_campaign_identity_missing')
    validate_submission(body)


def _banner(page, cid):
    return page.locator('[data-testid="continuous-run-progress-banner"]').filter(has_text=cid + ' ·')


def _stop(page, origin, cid):
    from playwright.sync_api import expect

    button = _banner(page, cid).get_by_role('button', name='Stop After Current Run')
    expect(button).to_be_enabled()
    url = origin + f'{RUNS}/{cid}/stop-after-current'
    with page.expect_response(lambda res: res.url == url and res.request.method == 'POST') as event:
        button.click()
    response = event.value
    if not response.ok or response.json().get('campaign_id') != cid:
        raise GateError('pending', 'graceful_stop_unconfirmed')


def _verify_identity(identity, sha, pin):
    if (not isinstance(identity, dict) or identity.get('m2_sha') != sha
            or identity.get('executor_sha') != sha or identity.get('source_tree') != pin['source_tree']):
        raise GateError('pending', 'deployment_sha_mismatch')
    if (not valid_frontend_build(identity, pin['frontend_build']['package_lock_sha256'])
            or any(identity[key] != pin[key] for key in PIN_FIELDS)):
        raise GateError('pending', 'deployment_unverified')
    wave_scope(identity, campaign_id(sha))
    return identity


def run_journey(page, origin, sha, pin, *, before_submit, on_running, wait=8.0, timeout=29_000,
                stop_requested=lambda: False, may_submit=lambda: True,
                on_settled=lambda: None, on_busy=lambda: None, on_idle=lambda: None):
    from playwright.sync_api import expect

    cid = campaign_id(sha)
    endpoint = f'{RELEASE}/{sha}'
    page.goto(origin + '/', wait_until='domcontentloaded')
    deadline = monotonic() + timeout
    submitted = stopped = observed = False
    initial_identity = None
    while monotonic() < deadline:
        record = _get(page, endpoint)
        if record.get('m2_sha') != sha:
            raise GateError('failed', 'release_status_sha_mismatch')
        state = record.get('state')
        if record.get('campaign_id') == cid:
            status = record.get('campaign_status')
            if state == 'running' and status in ACTIVE:
                if not observed:
                    on_running(cid)
                    expect(_banner(page, cid)).to_be_visible(timeout=30_000)
                    observed = True
                _verify_identity(record.get('identity'), sha, pin)
                if stop_requested() and not stopped and status == 'running':
                    _stop(page, origin, cid)
                    stopped = True
            elif status in {'completed', 'stopped_gracefully', 'failed'}:
                on_settled()
                identity = _verify_identity(record.get('identity'), sha, pin)
                if initial_identity is not None and identity != initial_identity:
                    raise GateError('failed', 'deployment_changed_during_run')
                if status == 'completed' and record.get('evidence'):
                    banner = _banner(page, cid)
                    expect(banner).to_contain_text('Iteration 1 / 1 · Completed', timeout=30_000)
                    expect(banner).to_contain_text(f'{cid} · {TARGET} · {CAP} deliv/run')
                    if record['evidence'].get('identity') != identity:
                        raise GateError('failed', 'deployment_changed_during_run')
                    receipt = release_receipt(record['evidence'], sha, rsi=record.get('rsi'))
                    receipt['identity']['frontend_build'] = identity['frontend_build']
                    return receipt
                if (status, state) in {('stopped_gracefully', 'cancelled'), ('failed', 'failed')}:
                    if state == 'cancelled':
                        expect(_banner(page, cid)).to_contain_text('Stopped gracefully', timeout=30_000)
                    return {'m2_sha': sha, 'campaign_id': cid, 'state': state,
                            'reason': _error(record, 'wave_failed').reason}
                raise _error(record, 'release_evidence_missing')
            else:
                # A known campaign with an unrecognized state may still be running.
                on_running(cid)
        elif record.get('reason') == 'awaiting_submission':
            if record.get('active_campaign_id'):
                on_busy()
                raise GateError('pending', 'campaign_busy')
            on_idle()
            if not submitted and may_submit():
                if stop_requested():
                    return {'m2_sha': sha, 'state': 'cancelled', 'reason': 'stopped_before_submission'}
                preflight = _get(page, endpoint + '/preflight?for_submission=true')
                if preflight.get('state') != 'ready':
                    raise _error(preflight, 'deployment_unverified')
                initial_identity = _verify_identity(preflight.get('identity'), sha, pin)
                _open_launcher(page)
                _fill(page)
                _submit(page, origin, sha, initial_identity, before_submit)
                submitted = True
        else:
            raise _error(record, 'release_status_invalid')
        sleep(wait)
    raise GateError('pending', 'browser_poll_timeout')
