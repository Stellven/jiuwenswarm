"""Exercise Bluezone report delivery with fixture GPUs and a loopback webhook."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import sqlite3
import threading
import time

import pytest

from jiuwenswarm.factory import bluezone_wave_worker, lab_discord
from jiuwenswarm.factory.bluezone_wave_dispatch import BluezoneWaveAgent, WaveMeasurementError, dispatch_wave
from jiuwenswarm.factory.gui_wave_isolation import gpu_locks
from jiuwenswarm.factory.lab_discord_outbox import DiscordNotificationOutbox
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher
from jiuwenswarm.factory.store import Store
from lab_discord_fixture import _parse_multipart, _start_mock_discord
from test_bluezone_wave_dispatch import isolate_wave_notifications, lock_dir, mismatch_tier, wave  # noqa: F401


@pytest.fixture
def hook(tmp_path, monkeypatch, isolate_wave_notifications):
    url, server, state = _start_mock_discord()
    try:
        path = tmp_path / 'webhook.url'
        path.write_text(url)
        monkeypatch.setenv(lab_discord.ENV_WEBHOOK_FILE, str(path))
        monkeypatch.delenv(lab_discord.ENV_NOTIFY_ON, raising=False)
        validate = lab_discord.validate_webhook_url
        monkeypatch.setattr(lab_discord, 'validate_webhook_url',
                            lambda value, **_: validate(value, allow_local=True))
        yield state
    finally:
        server.shutdown()
        server.server_close()


def test_verified_wave_posts_after_lease_release_and_replay_deduplicates(wave, hook):
    args, calls = wave
    home = args[0] / 'wave-lab'
    hook.update(entered=threading.Event(), release=threading.Event())
    with ThreadPoolExecutor() as pool:
        job = pool.submit(dispatch_wave, *deepcopy(args))
        try:
            assert hook['entered'].wait(5)
            assert default_dispatcher().status()['active_leases'] == {}
            with gpu_locks(args[2]):
                pass
        finally:
            hook['release'].set()
        receipt = job.result()[-1]
    calls.clear()
    assert dispatch_wave(*deepcopy(args))[-1] == receipt and not calls
    post, = hook['received']
    message, (_, markdown) = _parse_multipart(post['content_type'], post['body'])
    assert 'PASS' in message['embeds'][0]['title']
    assert 'bluezone-sm89' in json.dumps(message)
    assert b'decode_tokens_per_second' in markdown
    with Store(home) as store:
        envelope = store.read_artifact(receipt['task_id'], receipt['request_id'] + ':report.json')
    ledger = (home / 'discord-notifications.json').read_text()
    sent, = json.loads(ledger)['notifications'].values()
    assert (sent['request_id'], sent['report_sha256']) == (receipt['request_id'], envelope['sha256'])
    assert 'SUPER_SECRET_TOKEN_XYZ' not in ledger + json.dumps(receipt)


def test_outage_keeps_bound_intent_for_retry_after_restart(wave, hook, monkeypatch):
    args, calls = wave
    home = args[0] / 'wave-lab'
    hook['statuses'].append(503)
    receipt = dispatch_wave(*deepcopy(args))[-1]
    assert len(hook['received']) == 1
    calls.clear()

    def worker():
        notifier = lab_discord.DiscordReportNotifier(lab_discord.DiscordWebhookConfig.optional(),
                                                      state_file=home / 'discord-notifications.json')
        return DiscordNotificationOutbox(notifier, home)

    pending = worker().status(receipt['task_id'], receipt['request_id'])
    assert pending['status'] == 'pending' and 'SUPER_SECRET_TOKEN_XYZ' not in json.dumps(pending)
    later = time.time() + 60
    with monkeypatch.context() as changed:
        changed.setenv(lab_discord.ENV_NOTIFY_ON, 'approved')
        assert worker().process_pending(now=later) == []
    assert worker().process_pending(now=later)[0]['status'] == 'sent'
    assert dispatch_wave(*args)[-1] == receipt
    assert len(hook['received']) == 2 and not calls


@pytest.mark.parametrize('policy, expected', [('all', 1), ('approved', 0)])
def test_failed_wave_respects_notification_policy(wave, hook, monkeypatch, policy, expected):
    args, _ = wave
    monkeypatch.setenv(lab_discord.ENV_NOTIFY_ON, policy)

    def fail(*args, **kwargs):
        raise RuntimeError('fixture build failure')

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', fail)
    with pytest.raises(WaveMeasurementError):
        dispatch_wave(*args)
    assert len(hook['received']) == expected


@pytest.mark.parametrize('invalid', [False, True])
def test_enabling_notifications_does_not_publish_old_reports(wave, hook, monkeypatch, capsys, invalid):
    args, _ = wave
    with monkeypatch.context() as disabled:
        disabled.delenv(lab_discord.ENV_WEBHOOK_FILE)
        if invalid:
            disabled.setenv(lab_discord.ENV_WEBHOOK_URL, 'not-a-url/SENSITIVE_VALUE')
        receipt = dispatch_wave(*deepcopy(args))[-1]
    assert dispatch_wave(*args)[-1] == receipt
    assert hook['received'] == []
    assert 'SENSITIVE_VALUE' not in capsys.readouterr().err


def test_registration_outage_recovers_only_under_the_original_policy(wave, hook, monkeypatch):
    args, calls = wave
    append = Store.append_observation

    def locked(store, task_id, record):
        if record['kind'] == 'lab_discord_intent':
            raise sqlite3.OperationalError('report store temporarily busy')
        return append(store, task_id, record)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(Store, 'append_observation', locked)
        receipt = dispatch_wave(*deepcopy(args))[-1]
    assert receipt['outcome'] == 'completed' and not hook['received']
    calls.clear()
    with monkeypatch.context() as changed:
        changed.setenv(lab_discord.ENV_NOTIFY_ON, 'approved')
        assert dispatch_wave(*deepcopy(args))[-1] == receipt and not hook['received']
    assert dispatch_wave(*args)[-1] == receipt and not calls
    assert len(hook['received']) == 1


def test_report_inconsistent_with_native_results_cannot_authorize_an_intent(wave, hook, monkeypatch):
    args, _ = wave
    report = BluezoneWaveAgent.report

    def inconsistent(agent, rid, fields, files):
        return report(agent, rid, dict(fields, summary='Unrelated report'), files)

    monkeypatch.setattr(BluezoneWaveAgent, 'report', inconsistent)
    with pytest.raises(RuntimeError, match='differs from native Bluezone results'):
        dispatch_wave(*args)
    assert hook['received'] == []
    with Store(args[0] / 'wave-lab') as store:
        assert not store._db.execute("SELECT 1 FROM observations WHERE kind='lab_discord_intent'").fetchone()
