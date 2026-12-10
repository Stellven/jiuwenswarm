"""Unit and local HTTP integration tests for Lab report Discord webhook notifications."""
from __future__ import annotations

from http.server import ThreadingHTTPServer
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request

import pytest

from lab_discord_fixture import _parse_multipart, _start_mock_discord

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory import blobstore, lab_mailbox
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_collect import collect_pending
from jiuwenswarm.factory.lab_discord import (
    COLOR_FAIL,
    COLOR_PASS,
    DiscordReportNotifier,
    DiscordWebhookConfig,
    USER_AGENT,
    build_embed,
    main as discord_cli_main,
    read_webhook_url,
    redact_webhook_url,
    should_notify,
    validate_webhook_url,
)
from jiuwenswarm.factory.lab_discord_outbox import DiscordNotificationOutbox, notification_authorized
from jiuwenswarm.factory.lab_http import RemoteMailbox, serve as serve_mailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store


@pytest.fixture(autouse=True)
def _windows_posix_compat(monkeypatch):
    if sys.platform != 'win32':
        return
    import os
    import shutil
    import deploy.lab_agent.lab_loop_manager as llm

    if 'fcntl' not in sys.modules:
        _fcntl = types.ModuleType('fcntl')
        _fcntl.LOCK_EX = 2
        _fcntl.LOCK_SH = 1
        _fcntl.LOCK_NB = 4
        _fcntl.LOCK_UN = 8
        _fcntl.flock = lambda fd, op: None
        monkeypatch.setitem(sys.modules, 'fcntl', _fcntl)

    monkeypatch.setattr(Store, '_fsync_dir', staticmethod(lambda path: None))
    monkeypatch.setattr(blobstore, '_fsync_dir', lambda path: None)
    monkeypatch.setattr(llm, '_fsync_dir', lambda path: None)
    if hasattr(lab_mailbox, '_fsync_dir'):
        monkeypatch.setattr(lab_mailbox, '_fsync_dir', lambda path: None)

    def _win_promote(self, partial, sha256):
        dest = self.path(sha256)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(partial, dest)
        try:
            os.chmod(partial, 0o666)
        except OSError:
            pass
        partial.unlink(missing_ok=True)
        return dest

    monkeypatch.setattr(blobstore.BlobStore, '_promote', _win_promote)


def _sample_collected(*, valid: bool = True, verdict: str = 'pass', request_id: str = 'labreq-abcdef1234567890') -> dict:
    report = {
        'request_id': request_id,
        'package_id': 'labpkg-1234',
        'lab_task_id': 'mimo-fast-screen',
        'contract': 'mimo-mxfp4-spark-v2',
        'valid': valid,
        'verdict': verdict if valid else 'invalid',
        'outcome': 'completed' if verdict == 'pass' and valid else 'failed',
        'summary': 'Decode 18.4 tok/s, client TTFT 420 ms, all checks passed.' if verdict == 'pass' else 'Decode floor missed.',
        'lab': {'profile': 'spark-gb10', 'hardware': 'gn100-730a/spark-gb10'},
        'results': [
            {'arm': 'candidate', 'metric': 'decode_tokens_per_second', 'value': 18.42, 'unit': 'tokens/s', 'workload': 'short'},
            {'arm': 'candidate', 'metric': 'client_ttft_ms', 'value': 420.5, 'unit': 'ms', 'workload': 'short'},
        ],
        'checks': [
            {'id': 'smoke_completion', 'verdict': 'pass'},
            {'id': 'decode_floor', 'verdict': 'pass' if verdict == 'pass' else 'fail'},
        ],
        'problems': [] if valid else ['Report digest mismatch'],
        'files': [],
    }
    return {
        'request_id': request_id,
        'state': 'reported',
        'published': True,
        'valid': valid,
        'problems': [] if valid else ['Report digest mismatch'],
        'evidence_id': f'{request_id}:report',
        'report': report,
        'report_sha256': '9' * 64,
    }


REPO_ROOT = Path(__file__).resolve().parents[2]
STAR_CONTRACT = REPO_ROOT / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'


def _make_contract_and_package(store: Store, task_id: str, mailbox, tmp_path: Path, *,
                               lab_loop: bool = False) -> tuple[str, str]:
    contract_doc = json.loads(STAR_CONTRACT.read_text(encoding='utf-8'))
    contract_doc['contract_id'] = f'discord-test-{task_id}'
    contract_doc['extensions'] = {'factory.lab-loop': {'fixture': True}} if lab_loop else {}
    contract_path = tmp_path / f'{task_id}.contract.json'
    contract_path.write_text(json.dumps(contract_doc), encoding='utf-8')

    store.create_task(dict(task_id=task_id, objective='Compare build for Discord alert', contract_id=str(contract_path)))
    subjects = {name: dict(kind='stock', identity=dict(name=name)) for name in ('stock', 'cache')}
    lab_task = dict(
        schema='factory.lab-task/1',
        lab_task_id='ewc-discord-01',
        purpose='Keep or drop the cache build.',
        contract=dict(id=contract_doc['contract_id']),
        subjects=subjects,
        arms=dict(A=dict(subject='stock'), C3=dict(subject='cache', env={'LLAMA_EXPERT_WEIGHT_CACHE': '1'})),
        tests=[
            dict(id='parity', check='gate_unset_parity', arms=['C3']),
            dict(id='ttft', measure=['client_ttft_ms'], arms=['A', 'C3'], requests=['p512']),
        ],
        deliverables=dict(raw_samples=True, files=[dict(name='samples')]),
    )
    mgr = LabManager(store, mailbox=mailbox, route='mailbox')
    pkg = mgr.compose(task_id, lab_task)
    return pkg['package_id'], mgr.send(task_id, pkg['package_id'], f'idem-{task_id}')['request_id']


def _submit_fixture_report(mailbox, request_id: str, tmp_path: Path, *, verdict: str = 'pass') -> None:
    agent = LabAgent(mailbox, 'spark-lab', 'operator', 'spark-gb10')
    agent.accept(request_id, 'running fixture on spark')
    sample = tmp_path / f'{request_id}-samples.json'
    sample.write_text('[23.0, 24.0]\n', encoding='utf-8')
    report = dict(
        outcome='completed' if verdict == 'pass' else 'failed',
        summary='C3 first token sooner at 512 tokens.' if verdict == 'pass' else 'Parity check failed on C3.',
        results=[
            dict(test_id='ttft', arm='A', request='p512', metric='client_ttft_ms', unit='ms', samples=[50.0, 49.0]),
            dict(test_id='ttft', arm='C3', request='p512', metric='client_ttft_ms', unit='ms', samples=[23.0, 24.0]),
        ],
        checks=[dict(test_id='parity', check='gate_unset_parity', arm='C3', verdict=verdict)],
        limits=['Two repeats in this test.'],
    )
    agent.report(request_id, report, {'samples': sample})


def test_webhook_url_validation_and_redaction(tmp_path):
    valid = 'https://discord.com/api/webhooks/123456789012345678/abcDEF_123-xyz'
    assert validate_webhook_url(valid) == valid
    assert redact_webhook_url(valid) == 'https://discord.com/api/webhooks/123456789012345678/<redacted>'

    # Invite URLs are NOT webhook endpoints and must be rejected.
    with pytest.raises(ValueError):
        validate_webhook_url('https://discord.gg/example-invite')
    with pytest.raises(ValueError):
        validate_webhook_url('http://discord.com/api/webhooks/123/tok')
    with pytest.raises(ValueError):
        validate_webhook_url('https://example.com/api/webhooks/123/tok')

    hook_file = tmp_path / 'discord.url'
    hook_file.write_text('# comment line\n\n' + valid + '\n', encoding='utf-8')
    assert read_webhook_url(webhook_file=hook_file, env={}) == valid
    assert read_webhook_url(env={'FACTORY_LAB_DISCORD_WEBHOOK_URL': valid}) == valid
    assert read_webhook_url(env={'FACTORY_LAB_DISCORD_WEBHOOK_FILE': str(hook_file)}) == valid
    assert read_webhook_url(env={}) is None
    # The checked-in Manager config accepts only file references, never inline secrets.
    assert not DiscordWebhookConfig.from_sources(config_block={'webhook_url': valid}, env={}).enabled
    for timeout in (0, -1, float('inf'), float('nan')):
        with pytest.raises(ValueError, match='finite and positive'):
            DiscordWebhookConfig.from_sources(timeout_s=timeout, env={})


def test_should_notify_modes_and_embed_formatting():
    passed = _sample_collected(valid=True, verdict='pass')
    failed = _sample_collected(valid=True, verdict='fail')
    invalid = _sample_collected(valid=False, verdict='invalid')

    assert should_notify(passed, 'all')[0] is True
    assert should_notify(failed, 'all')[0] is True
    assert should_notify(invalid, 'all')[0] is True

    assert should_notify(passed, 'approved')[0] is True
    assert should_notify(failed, 'approved')[0] is False
    assert should_notify(invalid, 'approved')[0] is False

    embed_pass = build_embed(passed, task_id='t-pass', target_id='spark-01', factory_run_id='run-1')
    assert embed_pass['color'] == COLOR_PASS
    assert 'PASS' in embed_pass['title']
    assert any(f['name'] == 'Key Metrics' and 'decode_tokens_per_second' in f['value'] for f in embed_pass['fields'])
    assert '9999999999999999' in embed_pass['footer']['text']

    embed_fail = build_embed(failed, task_id='t-fail', target_id='spark-01')
    assert embed_fail['color'] == COLOR_FAIL
    assert 'FAIL' in embed_fail['title']

    embed_invalid = build_embed(invalid, task_id='t-inv')
    assert embed_invalid['color'] == COLOR_FAIL
    assert any(f['name'] == 'Problems' and 'digest mismatch' in f['value'].lower() for f in embed_invalid['fields'])


def test_notifier_delivers_multipart_idempotently_and_handles_retry_and_errors(tmp_path):
    url, srv, state = _start_mock_discord({'statuses': [429, 200]})
    try:
        ledger = tmp_path / 'discord-notifications.json'
        cfg = DiscordWebhookConfig.from_sources(
            webhook_url=url,
            notify_on='all',
            attach_markdown=True,
            timeout_s=5.0,
            allow_local=True,
            env={},
        )
        notifier = DiscordReportNotifier(cfg, state_file=ledger)
        collected = _sample_collected(valid=True, verdict='pass')

        # 429 followed by 200 succeeds on retry.
        res1 = notifier.notify_report(collected, task_id='task-1', target_id='spark-01')
        assert res1['status'] == 'sent'
        assert res1['message_id'] is not None
        assert len(state['received']) == 2
        final_req = state['received'][-1]
        assert 'wait=true' in final_req['path']
        assert final_req['user_agent'] == USER_AGENT
        payload, attachment = _parse_multipart(final_req['content_type'], final_req['body'])
        assert payload['embeds'][0]['color'] == COLOR_PASS
        assert attachment is not None
        assert attachment[0].endswith('.md')
        assert b'decode_tokens_per_second' in attachment[1]

        # Idempotent across both same instance and fresh instance reloaded from disk.
        res2 = notifier.notify_report(collected, task_id='task-1', target_id='spark-01')
        assert res2['status'] == 'already_sent'
        reloaded = DiscordReportNotifier(cfg, state_file=ledger)
        res3 = reloaded.notify_report(collected, task_id='task-1', target_id='spark-01')
        assert res3['status'] == 'already_sent'
        assert len(state['received']) == 2

        # Failure returns fail-soft receipt with redacted token and does NOT poison idempotency.
        state['statuses'].append(500)
        failed_col = _sample_collected(valid=True, verdict='fail', request_id='labreq-fail999900001111')
        res_err = reloaded.notify_report(failed_col, task_id='task-2', target_id='spark-01')
        assert res_err['status'] == 'failed'
        assert 'SUPER_SECRET_TOKEN_XYZ' not in res_err['error']
        assert '<redacted>' in res_err['error']

        # Subsequent attempt after Discord recovers still delivers.
        res_ok = reloaded.notify_report(failed_col, task_id='task-2', target_id='spark-01')
        assert res_ok['status'] == 'sent'
        assert len(state['received']) == 4
    finally:
        srv.shutdown()
        srv.server_close()


def test_lab_collect_triggers_discord_notification(tmp_path):
    url, srv, state = _start_mock_discord()
    try:
        home = tmp_path / 'factory-home'
        mb_root = tmp_path / 'mailbox'
        mb = Mailbox(mb_root)
        with Store(home) as store:
            _, req_id = _make_contract_and_package(store, 'task-collect-1', mb, tmp_path)
            mgr = LabManager(store, mb, route='mailbox')
            _submit_fixture_report(mb, req_id, tmp_path, verdict='pass')

            cfg = DiscordWebhookConfig.from_sources(
                webhook_url=url,
                notify_on='all',
                attach_markdown=True,
                allow_local=True,
                env={},
            )
            notifier = DiscordReportNotifier(cfg, state_file=home / 'discord-notifications.json')
            logs = []
            collect_pending(store, manager=mgr, log=logs.append, notifier=notifier)
            body_sha = mgr.report('task-collect-1', req_id)['report_sha256']
            envelope_sha = store.read_artifact('task-collect-1', f'{req_id}:report.json')['sha256']
            assert body_sha != envelope_sha  # This is the cross-entrypoint regression from review.

        assert len(logs) == 1
        assert logs[0]['state'] == 'reported'
        assert logs[0]['discord'] == 'pending'
        assert state['received'] == []
        delivered = DiscordNotificationOutbox(notifier, home).process_pending()
        assert delivered[0]['status'] == 'sent'
        assert delivered[0]['report_sha256'] == envelope_sha
        assert len(state['received']) == 1
        payload, attachment = _parse_multipart(state['received'][0]['content_type'], state['received'][0]['body'])
        assert 'PASS' in payload['embeds'][0]['title']
        assert any(f['name'] == 'Key Metrics' and 'client_ttft_ms' in f['value'] for f in payload['embeds'][0]['fields'])
        assert attachment is not None
        assert attachment[0].startswith('lab-report-')
        assert b'client_ttft_ms' in attachment[1]
        hook_file = tmp_path / 'webhook.url'
        hook_file.write_text(url, encoding='utf-8')
        assert discord_cli_main(['--home', str(home), '--task-id', 'task-collect-1', '--request-id', req_id,
                                 '--webhook-file', str(hook_file), '--allow-local']) == 0
        assert len(state['received']) == 1
        with Store(home) as store:
            # The low-level notifier also normalizes a caller passing the body digest.
            result = LabManager(store, mb, route='mailbox').report('task-collect-1', req_id)
            assert notifier.notify_report(result, task_id='task-collect-1', store=store)['status'] == 'already_sent'
    finally:
        srv.shutdown()
        srv.server_close()


def test_nspark_lab_manager_notifies_discord_and_fails_soft(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_LAB_DISCORD_WEBHOOK_URL', raising=False)
    monkeypatch.delenv('FACTORY_LAB_DISCORD_WEBHOOK_FILE', raising=False)

    discord_url, discord_srv, discord_state = _start_mock_discord()
    mb_dir = tmp_path / 'spark-mailbox'
    mb_srv = serve_mailbox(mb_dir, host='127.0.0.1', port=0, factory_token='ftok', lab_token='ltok', rsi_token='rtok')
    mb_thread = threading.Thread(target=mb_srv.serve_forever, daemon=True)
    mb_thread.start()
    mb_url = f'http://127.0.0.1:{mb_srv.server_port}'

    try:
        tok_f = tmp_path / 'factory.tok'
        tok_r = tmp_path / 'rsi.tok'
        hook_file = tmp_path / 'discord.webhook'
        tok_f.write_text('ftok\n', encoding='utf-8')
        tok_r.write_text('rtok\n', encoding='utf-8')
        hook_file.write_text(discord_url + '\n', encoding='utf-8')

        cfg_path = tmp_path / 'sparks.json'
        cfg_path.write_text(json.dumps({
            'factory_home': str(tmp_path / 'lab-home' / 'factory'),
            'factory_token_file': str(tok_f),
            'rsi_token_file': str(tok_r),
            'targets': [{
                'target_id': 'spark-01',
                'team_id': 'team-a',
                'profile': 'spark-gb10',
                'enabled': True,
                'mailbox_url': mb_url,
                'factory_token_file': str(tok_f),
                'rsi_token_file': str(tok_r),
            }],
            'discord': {
                'enabled': True,
                'webhook_url_file': str(hook_file),
                'notify_on': 'all',
                'attach_markdown': True,
                'allow_local': True,
            },
        }), encoding='utf-8')

        manager = NSparkLabManager(cfg_path)
        assert manager.discord.enabled is True
        summary = manager.discord.status_summary()
        assert summary['enabled'] is True
        assert 'webhook_url' not in summary  # Never expose URL on unauthenticated health.

        # Case 1: PASS report notifies Discord automatically when collected.
        with Store(manager.factory_home) as store:
            _, req_pass = _make_contract_and_package(store, 'task-mgr-pass', manager._mailbox('spark-01', 'factory'), tmp_path)
        _submit_fixture_report(RemoteMailbox(mb_url, token='ltok'), req_pass, tmp_path, verdict='pass')

        rec_pass = {
            'run_id': 'labrun-pass01',
            'factory_run_id': 'frun-pass01',
            'task_id': 'task-mgr-pass',
            'target_id': 'spark-01',
            'request_id': req_pass,
            'state': 'requested',
            '_notification_authorized': True,
            '_instructions': {'auto_request_diagnosis': False},
        }
        manager.runs['labrun-pass01'] = dict(rec_pass)
        manager._collect_experiment(rec_pass)
        assert manager.run('labrun-pass01')['discord_notification']['status'] == 'pending'
        assert discord_state['received'] == []
        assert manager.discord_outbox.process_pending()[0]['status'] == 'sent'

        stored_pass = manager.run('labrun-pass01')
        assert stored_pass['state'] == 'reported'
        assert stored_pass['report_valid'] is True
        assert stored_pass['discord_notification']['status'] == 'sent'
        assert len(discord_state['received']) == 1
        payload1, attach1 = _parse_multipart(
            discord_state['received'][0]['content_type'],
            discord_state['received'][0]['body'],
        )
        assert payload1['embeds'][0]['color'] == COLOR_PASS
        assert attach1 is not None

        # Case 2: FAIL report when Discord returns HTTP 500 still collects & stores report without crashing.
        discord_state['statuses'].append(500)
        with Store(manager.factory_home) as store:
            _, req_fail = _make_contract_and_package(store, 'task-mgr-fail', manager._mailbox('spark-01', 'factory'), tmp_path)
        _submit_fixture_report(RemoteMailbox(mb_url, token='ltok'), req_fail, tmp_path, verdict='fail')

        rec_fail = {
            'run_id': 'labrun-fail01',
            'factory_run_id': 'frun-fail01',
            'task_id': 'task-mgr-fail',
            'target_id': 'spark-01',
            'request_id': req_fail,
            'state': 'requested',
            '_notification_authorized': True,
            '_instructions': {'auto_request_diagnosis': False},
        }
        manager.runs['labrun-fail01'] = dict(rec_fail)
        # Even a renderer failure must leave the report and measurement index usable.
        from jiuwenswarm.factory import lab_discord
        with monkeypatch.context() as patch:
            def broken_renderer(*args, **kwargs):
                raise RuntimeError(f'cannot render {discord_url}')
            patch.setattr(lab_discord, 'render_markdown_attachment', broken_renderer)
            manager._collect_experiment(rec_fail)
            assert manager.discord_outbox.process_pending()[0]['status'] == 'failed'
        render_failed = manager.run('labrun-fail01')
        assert render_failed['state'] == 'reported'
        assert render_failed['report_valid'] is True
        assert render_failed['indexed_measurements'] > 0
        assert render_failed['discord_notification']['status'] == 'pending'
        assert 'SUPER_SECRET_TOKEN_XYZ' not in render_failed['discord_notification']['error']
        assert len(discord_state['received']) == 1
        manager._collect_experiment(rec_fail)
        assert manager.discord_outbox.process_pending(now=time.time() + 10)[0]['status'] == 'failed'

        stored_fail = manager.run('labrun-fail01')
        assert stored_fail['state'] == 'reported'
        assert stored_fail['report_valid'] is True
        assert stored_fail['indexed_measurements'] > 0
        assert stored_fail['discord_notification']['status'] == 'pending'
        assert 'SUPER_SECRET_TOKEN_XYZ' not in stored_fail['discord_notification']['error']
        assert len(discord_state['received']) == 2

        # Case 3: CLI one-shot test message works with --webhook-file --allow-local.
        rc = discord_cli_main([
            '--webhook-file', str(hook_file),
            '--allow-local',
            '--test-message', 'Hello from JiuwenSwarm Lab test',
        ])
        assert rc == 0
        assert len(discord_state['received']) == 3

        # Case 4: CLI stored-report send + idempotency + --force resend.
        rc_store_1 = discord_cli_main([
            '--webhook-file', str(hook_file),
            '--allow-local',
            '--home', str(manager.factory_home),
            '--task-id', 'task-mgr-pass',
            '--request-id', req_pass,
        ])
        assert rc_store_1 == 0
        assert len(discord_state['received']) == 3  # Manager already sent this report.

        rc_store_2 = discord_cli_main([
            '--webhook-file', str(hook_file),
            '--allow-local',
            '--home', str(manager.factory_home),
            '--task-id', 'task-mgr-pass',
            '--request-id', req_pass,
        ])
        assert rc_store_2 == 0
        assert len(discord_state['received']) == 3  # Idempotent skip

        rc_store_force = discord_cli_main([
            '--webhook-file', str(hook_file),
            '--allow-local',
            '--home', str(manager.factory_home),
            '--task-id', 'task-mgr-pass',
            '--request-id', req_pass,
            '--force',
        ])
        assert rc_store_force == 0
        assert len(discord_state['received']) == 4
    finally:
        mb_srv.shutdown()
        mb_srv.server_close()
        discord_srv.shutdown()
        discord_srv.server_close()


def test_default_disabled_and_approved_only_mode(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_LAB_DISCORD_WEBHOOK_URL', raising=False)
    monkeypatch.delenv('FACTORY_LAB_DISCORD_WEBHOOK_FILE', raising=False)
    monkeypatch.delenv('FACTORY_LAB_DISCORD_NOTIFY_ON', raising=False)

    # Without discord config or env vars, NSparkLabManager initializes cleanly with discord disabled.
    tok_f = tmp_path / 'f.tok'
    tok_r = tmp_path / 'r.tok'
    tok_f.write_text('ftok\n', encoding='utf-8')
    tok_r.write_text('rtok\n', encoding='utf-8')
    cfg_path = tmp_path / 'sparks-no-discord.json'
    cfg_path.write_text(json.dumps({
        'factory_home': str(tmp_path / 'home-nodiscord' / 'factory'),
        'factory_token_file': str(tok_f),
        'rsi_token_file': str(tok_r),
        'targets': [{
            'target_id': 'spark-01',
            'team_id': 'team-a',
            'profile': 'spark-gb10',
            'enabled': True,
            'mailbox_url': 'http://127.0.0.1:9999',
            'factory_token_file': str(tok_f),
            'rsi_token_file': str(tok_r),
        }],
    }), encoding='utf-8')
    mgr_disabled = NSparkLabManager(cfg_path)
    assert mgr_disabled.discord.enabled is False
    assert mgr_disabled.discord.notify_report(_sample_collected(), task_id='t')['status'] == 'disabled'

    # Approved-only mode skips fail reports and delivers pass reports.
    url, srv, state = _start_mock_discord()
    try:
        cfg = DiscordWebhookConfig.from_sources(
            webhook_url=url,
            notify_on='approved',
            attach_markdown=False,
            allow_local=True,
            env={},
        )
        notifier = DiscordReportNotifier(cfg, state_file=tmp_path / 'approved-only.json')
        skipped = notifier.notify_report(_sample_collected(valid=True, verdict='fail'), task_id='t-fail')
        assert skipped['status'] == 'skipped'
        assert len(state['received']) == 0

        sent = notifier.notify_report(_sample_collected(valid=True, verdict='pass'), task_id='t-pass')
        assert sent['status'] == 'sent'
        assert len(state['received']) == 1
        assert state['received'][0]['content_type'].startswith('application/json')
    finally:
        srv.shutdown()
        srv.server_close()


def test_parallel_processes_share_notification_receipts(tmp_path):
    url, srv, state = _start_mock_discord()
    workers = []
    try:
        ledger = tmp_path / 'receipts.json'
        script = (
            'import json, sys; from pathlib import Path; '
            'from jiuwenswarm.factory.lab_discord import DiscordWebhookConfig, DiscordReportNotifier; '
            'cfg = DiscordWebhookConfig.from_sources(webhook_url=sys.argv[1], allow_local=True, env={}); '
            'notifier = DiscordReportNotifier(cfg, state_file=Path(sys.argv[2])); '
            'print(json.dumps(notifier.notify_report(json.loads(sys.argv[3]), task_id="same-task")))'
        )
        for _ in range(2):
            workers.append(subprocess.Popen(
                [sys.executable, '-c', script, url, str(ledger), json.dumps(_sample_collected())],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        receipts = []
        for worker in workers:
            out, err = worker.communicate(timeout=30)
            assert worker.returncode == 0, err
            receipts.append(json.loads(out))
        assert sorted(r['status'] for r in receipts) == ['already_sent', 'sent']
        assert len(state['received']) == 1

        # A different request is retained alongside the first after another process wrote it.
        cfg = DiscordWebhookConfig.from_sources(webhook_url=url, allow_local=True, env={})
        notifier = DiscordReportNotifier(cfg, state_file=ledger)
        assert notifier.notify_report(_sample_collected(request_id='labreq-other'), task_id='same-task')['status'] == 'sent'
        assert len(json.loads(ledger.read_text())['notifications']) == 2
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.communicate()
        srv.shutdown()
        srv.server_close()


def test_corrupt_receipt_ledger_and_unreachable_webhook_fail_soft(tmp_path):
    url, srv, state = _start_mock_discord()
    ledger = tmp_path / 'receipts.json'
    ledger.write_text('{broken', encoding='utf-8')
    cfg = DiscordWebhookConfig.from_sources(webhook_url=url, allow_local=True, timeout_s=0.2, env={})
    try:
        result = DiscordReportNotifier(cfg, state_file=ledger).notify_report(_sample_collected(), task_id='t')
        assert result['status'] == 'failed'
        assert state['received'] == []
        assert ledger.read_text() == '{broken'
    finally:
        srv.shutdown()
        srv.server_close()
    # The closed loopback port exercises a real connection failure, without third-party traffic.
    failed = DiscordReportNotifier(cfg).notify_report(_sample_collected(), task_id='t')
    assert failed['status'] == 'failed'
    assert 'SUPER_SECRET_TOKEN_XYZ' not in failed['error']


def test_long_and_malformed_reports_still_produce_valid_notifications(tmp_path):
    url, srv, state = _start_mock_discord()
    cfg = DiscordWebhookConfig.from_sources(webhook_url=url, allow_local=True, env={})
    notifier = DiscordReportNotifier(cfg, state_file=tmp_path / 'receipts.json')
    try:
        collected = _sample_collected(valid=False)
        collected['evidence_id'] = 'e' * 2000
        collected['problems'] = ['problem ' * 50] * 6
        collected['report'].update({
            'summary': 'summary ' * 200, 'lab_task_id': 'l' * 300,
            'contract': {'id': 'c' * 300}, 'outcome': 'o' * 300,
            'results': [{'metric': 'm' * 800, 'value': 1}],
            'checks': [{'check': 'k' * 1000, 'verdict': 'fail'}],
        })
        assert notifier.notify_report(collected, task_id='t' * 1000)['status'] == 'sent'
        payload, attachment = _parse_multipart(state['received'][0]['content_type'], state['received'][0]['body'])
        assert 'INVALID' in payload['embeds'][0]['title']
        assert attachment and 'summary ' * 200 in attachment[1].decode('utf-8')
        malformed = _sample_collected(valid=False, request_id='labreq-malformed')
        malformed['report'].update(results=42, checks=42)
        assert notifier.notify_report(malformed, task_id='task-malformed')['status'] == 'sent'
        assert len(state['received']) == 2
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def notification_lab(tmp_path, monkeypatch):
    for name in ('FACTORY_LAB_DISCORD_WEBHOOK_URL', 'FACTORY_LAB_DISCORD_WEBHOOK_FILE',
                 'FACTORY_LAB_DISCORD_NOTIFY_ON'):
        monkeypatch.delenv(name, raising=False)
    discord_url, discord_server, state = _start_mock_discord()
    mailbox_server = serve_mailbox(tmp_path / 'mailbox', host='127.0.0.1', port=0,
                                  factory_token='ftok', lab_token='ltok', rsi_token='rtok')
    threading.Thread(target=mailbox_server.serve_forever, daemon=True).start()
    mailbox_url = f'http://127.0.0.1:{mailbox_server.server_port}'
    factory_token = tmp_path / 'factory.token'
    rsi_token = tmp_path / 'rsi.token'
    factory_token.write_text('ftok', encoding='utf-8')
    rsi_token.write_text('rtok', encoding='utf-8')
    hook_file = tmp_path / 'webhook.url'
    hook_file.write_text(discord_url, encoding='utf-8')
    config_path = tmp_path / 'manager.json'
    config = {
        'factory_home': str(tmp_path / 'home' / 'factory'),
        'factory_token_file': str(factory_token), 'rsi_token_file': str(rsi_token),
        'targets': [{'target_id': 'spark-01', 'team_id': 'team-a', 'profile': 'spark-gb10',
                     'enabled': True, 'mailbox_url': mailbox_url,
                     'factory_token_file': str(factory_token), 'rsi_token_file': str(rsi_token)}],
        'discord': {'webhook_url_file': str(hook_file), 'allow_local': True},
    }
    config_path.write_text(json.dumps(config), encoding='utf-8')
    manager = NSparkLabManager(config_path)
    gateway = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(manager))
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    lab = types.SimpleNamespace(manager=manager, config_path=config_path, config=config, state=state,
                                hook_file=hook_file, mailbox_url=mailbox_url,
                                gateway_url=f'http://127.0.0.1:{gateway.server_port}')
    try:
        yield lab
    finally:
        if state.get('release') is not None:
            state['release'].set()
        manager.close()
        for server in (gateway, mailbox_server, discord_server):
            server.shutdown()
            server.server_close()


def _ready_notification_report(lab, tmp_path, task_id, *, trusted=True, verdict='pass'):
    manager = lab.manager
    with Store(manager.factory_home) as store:
        _, request_id = _make_contract_and_package(store, task_id, manager._mailbox('spark-01', 'factory'), tmp_path)
    _submit_fixture_report(RemoteMailbox(lab.mailbox_url, token='ltok'), request_id, tmp_path, verdict=verdict)
    record = dict(run_id='run-' + task_id, factory_run_id='factory-' + task_id, task_id=task_id,
                  target_id='spark-01', request_id=request_id, state='requested', created_at='fixture',
                  _instructions={'auto_request_diagnosis': False})
    if trusted:
        record['_notification_authorized'] = True
    manager.runs[record['run_id']] = record
    manager._save_state()
    return record


def _wait_for_notification(outbox, task_id, request_id, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        receipt = outbox.status(task_id, request_id)
        if receipt and receipt.get('status') in ('sent', 'already_sent'):
            return receipt
        time.sleep(0.02)
    pytest.fail(f'Notification did not complete: {outbox.status(task_id, request_id)}')


@pytest.mark.parametrize('bad_settings', [
    {'webhook_url_file': 'missing-SUPER_SECRET_TOKEN_XYZ'},
    {'notify_on': 'SUPER_SECRET_TOKEN_XYZ'},
    {'timeout_s': 'SUPER_SECRET_TOKEN_XYZ'},
    {'timeout_s': float('nan')},
    {'webhook_url_file': ['SUPER_SECRET_TOKEN_XYZ']},
    {'webhook_url_file': '~codex-no-such-notification-user/SUPER_SECRET_TOKEN_XYZ'},
])
def test_invalid_optional_settings_do_not_stop_manager(notification_lab, tmp_path, capsys, bad_settings):
    lab = notification_lab
    lab.config['discord'].update(bad_settings)
    lab.config_path.write_text(json.dumps(lab.config), encoding='utf-8')
    record = _ready_notification_report(lab, tmp_path, 'invalid-config')
    manager = NSparkLabManager(lab.config_path)
    assert not manager.discord.enabled
    assert manager.discord.status_summary()['configuration_error']
    manager._collect_experiment(record)
    collected = manager.run(record['run_id'])
    assert collected['state'] == 'reported' and collected['report_valid']
    assert collected['indexed_measurements'] > 0
    assert lab.state['received'] == []
    diagnostic = capsys.readouterr().err
    assert 'Discord notifications disabled' in diagnostic
    assert 'SUPER_SECRET_TOKEN_XYZ' not in diagnostic


def test_missing_webhook_file_does_not_stop_collector(notification_lab, tmp_path, monkeypatch, capsys):
    from jiuwenswarm.factory import lab_collect
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'collector-config')
    mailbox = lab.manager._mailbox('spark-01', 'factory')
    monkeypatch.setattr(lab_collect, 'LabManager', lambda store: LabManager(store, mailbox, route='mailbox'))
    lab_collect.main(['--home', str(lab.manager.factory_home), '--once', '--discord-webhook-file',
                      str(tmp_path / 'missing-SUPER_SECRET_TOKEN_XYZ')])
    with Store(lab.manager.factory_home) as store:
        assert store.read(record['task_id'], record['request_id'] + ':report')['values']['valid']
    assert lab.state['received'] == []
    diagnostic = capsys.readouterr().err
    assert 'Discord notifications disabled' in diagnostic and 'SUPER_SECRET_TOKEN_XYZ' not in diagnostic


@pytest.mark.parametrize('entrypoint', ['collector', 'manager'])
def test_notification_recovers_after_exit_following_report_commit(notification_lab, tmp_path, monkeypatch, entrypoint):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'crash-' + entrypoint)
    real_report = LabManager.report

    def commit_then_exit(*args, **kwargs):
        real_report(*args, **kwargs)
        raise SystemExit('injected exit after report commit')

    with monkeypatch.context() as patch:
        patch.setattr(LabManager, 'report', commit_then_exit)
        with pytest.raises(SystemExit, match='injected exit'):
            if entrypoint == 'manager':
                lab.manager._collect_experiment(record)
            else:
                with Store(lab.manager.factory_home) as store:
                    collect_pending(store, manager=LabManager(store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox'),
                                    notifier=lab.manager.discord, log=lambda _: None)
    assert lab.state['received'] == []
    with Store(lab.manager.factory_home) as store:
        assert store.read(record['task_id'], record['request_id'] + ':report')['values']['valid']
        # This report no longer appears in collect_pending's SQL. Recovery must use durable intent.
        logs = []
        collect_pending(store, log=logs.append)
        assert not logs
    recovered_manager = NSparkLabManager(lab.config_path)
    recovered_manager.discord_outbox.start()
    try:
        receipt = _wait_for_notification(recovered_manager.discord_outbox, record['task_id'], record['request_id'])
        assert receipt['status'] == 'sent'
        assert len(lab.state['received']) == 1
        assert recovered_manager.discord_outbox.process_pending() == []
    finally:
        recovered_manager.close()


def test_slow_webhook_does_not_block_later_report_collection(notification_lab, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    lab = notification_lab
    first = _ready_notification_report(lab, tmp_path, 'slow-first')
    second = _ready_notification_report(lab, tmp_path, 'slow-second')
    lab.state['entered'] = threading.Event()
    lab.state['release'] = threading.Event()
    lab.manager._collect_experiment(first)
    lab.manager.discord_outbox.start()
    assert lab.state['entered'].wait(5)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            # First POST cannot finish until release is set below, but collection must finish now.
            executor.submit(lab.manager._collect_experiment, second).result(timeout=2)
        collected = lab.manager.run(second['run_id'])
        assert collected['state'] == 'reported' and collected['report_valid']
        assert collected['indexed_measurements'] > 0
        assert not lab.state['release'].is_set()
        assert len(lab.state['received']) == 1
    finally:
        lab.state['release'].set()
    _wait_for_notification(lab.manager.discord_outbox, first['task_id'], first['request_id'])
    _wait_for_notification(lab.manager.discord_outbox, second['task_id'], second['request_id'])
    assert len(lab.state['received']) == 2


def test_legacy_experiment_requires_factory_admission_for_notifications(notification_lab, tmp_path):
    lab = notification_lab
    payload = {'wait': False, 'idem_key': 'authorized', 'team_id': 'team-a', '_notification_authorized': True}
    url = lab.gateway_url + '/v1/experiments'
    for token, expected_status in ((None, 401), ('rtok', 403)):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req, timeout=5)
        assert error.value.code == expected_status
    assert lab.manager.runs == {}
    assert not lab.manager.discord_outbox.path.exists()

    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ftok'})
    with urllib.request.urlopen(req, timeout=5) as response:
        admitted = json.load(response)
    assert admitted['state'] == 'queued'
    record = lab.manager.runs[admitted['run_id']]
    assert record['_notification_authorized'] is True
    lab.manager._publish_experiment(record)
    record = lab.manager.runs[admitted['run_id']]
    agent = LabAgent(RemoteMailbox(lab.mailbox_url, token='ltok'), 'spark-lab', 'operator', 'spark-gb10')
    request_id = record['request_id']
    agent.accept(request_id)
    package = agent.mailbox.package(request_id)
    results, checks = [], []
    for test in package['lab_task']['tests']:
        for arm in test['arms']:
            if 'check' in test:
                checks.append(dict(test_id=test['id'], check=test['check'], arm=arm, verdict='pass'))
            for metric in test.get('measure', []):
                for request in test.get('requests', [None]):
                    row = dict(test_id=test['id'], arm=arm, metric=metric, value=1, samples=[1],
                               unit=package['contract']['document']['measurement']['metrics'][metric]['unit'])
                    if request:
                        row['request'] = request
                    results.append(row)
    agent.report(request_id, dict(outcome='completed', summary='Authenticated boundary fixture', results=results,
                                  checks=checks, sections=dict(setup='Fixture', results='Passed', deviations='None')))
    lab.manager._collect_experiment(record)
    assert lab.manager.run(record['run_id'])['report_valid']
    lab.manager.discord_outbox.start()
    _wait_for_notification(lab.manager.discord_outbox, record['task_id'], request_id)
    assert len(lab.state['received']) == 1

    # Restored pre-authentication records remain ineligible, even when their reports are valid.
    legacy = _ready_notification_report(lab, tmp_path, 'legacy-untrusted', trusted=False)
    restored = NSparkLabManager(lab.config_path)
    restored._collect_experiment(legacy)
    assert restored.run(legacy['run_id'])['report_valid']
    assert restored.run(legacy['run_id'])['discord_notification']['reason'] == 'untrusted_legacy_admission'
    assert restored.discord_outbox.status(legacy['task_id'], legacy['request_id']) is None
    assert len(lab.state['received']) == 1


def test_collector_manager_and_cli_share_one_persisted_digest(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'all-entrypoints')
    with Store(lab.manager.factory_home) as store:
        manager = LabManager(store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox')
        collect_pending(store, manager=manager, notifier=lab.manager.discord, log=lambda _: None)
        persisted_sha = store.read_artifact(record['task_id'], record['request_id'] + ':report.json')['sha256']
    assert lab.manager.discord_outbox.process_pending()[0]['report_sha256'] == persisted_sha
    lab.manager._collect_experiment(record)
    assert lab.manager.run(record['run_id'])['discord_notification']['report_sha256'] == persisted_sha
    assert lab.manager.discord_outbox.process_pending() == []
    assert discord_cli_main(['--home', str(lab.manager.factory_home), '--task-id', record['task_id'],
                             '--request-id', record['request_id'], '--webhook-file', str(lab.hook_file),
                             '--allow-local']) == 0
    assert len(lab.state['received']) == 1


def test_worker_exit_after_send_recovers_without_duplicate(notification_lab, tmp_path, monkeypatch):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'worker-exit')
    lab.manager._collect_experiment(record)
    actual_notify = lab.manager.discord.notify_report

    def exit_after_sent(*args, **kwargs):
        assert actual_notify(*args, **kwargs)['status'] == 'sent'
        raise SystemExit('worker exits before acknowledging its queue entry')

    with monkeypatch.context() as patch:
        patch.setattr(lab.manager.discord, 'notify_report', exit_after_sent)
        with pytest.raises(SystemExit, match='worker exits'):
            lab.manager.discord_outbox.process_pending()
    assert len(lab.state['received']) == 1
    restarted = NSparkLabManager(lab.config_path)
    assert restarted.discord_outbox.process_pending() == []  # The unfinished lease is still held.
    assert restarted.discord_outbox.process_pending(now=time.time() + 70)[0]['status'] == 'already_sent'
    assert len(lab.state['received']) == 1


@pytest.mark.parametrize('other_channel', [False, True])
@pytest.mark.parametrize('verdict', ['pass', 'fail'])
def test_workers_preserve_intended_destination_and_policy(notification_lab, tmp_path, other_channel, verdict):
    lab = notification_lab
    lab.manager.discord.config.notify_on = 'approved'
    record = _ready_notification_report(lab, tmp_path, 'bound-destination', verdict=verdict)
    lab.manager._collect_experiment(record)
    url, server, state = _start_mock_discord()
    try:
        cfg = DiscordWebhookConfig.from_sources(
            webhook_url=url if other_channel else lab.hook_file.read_text(), notify_on='all', allow_local=True, env={})
        other = DiscordNotificationOutbox(DiscordReportNotifier(cfg, state_file=lab.manager.discord.state_file),
                                         lab.manager.factory_home)
        assert other.register(record['task_id'], record['request_id'])['reason'] == 'destination_policy_mismatch'
        assert other.process_pending() == []
        assert state['received'] == lab.state['received'] == []
        receipts = lab.manager.discord_outbox.process_pending()
        assert receipts[0]['status'] == ('sent' if verdict == 'pass' else 'skipped')
        assert len(lab.state['received']) == (1 if verdict == 'pass' else 0)
        assert state['received'] == []
    finally:
        server.shutdown()
        server.server_close()


def test_collector_recovers_intent_after_outbox_database_lock(notification_lab, tmp_path):
    import sqlite3
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'locked-registration')
    with lab.manager.discord_outbox._connect():
        pass
    lock = sqlite3.connect(lab.manager.discord_outbox.path, isolation_level=None)
    lock.execute('BEGIN IMMEDIATE')
    logs = []
    try:
        with Store(lab.manager.factory_home) as store:
            collector = LabManager(store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox')
            collect_pending(store, manager=collector, notifier=lab.manager.discord, log=logs.append)
            assert store.read(record['task_id'], record['request_id'] + ':report')['values']['valid']
            assert store.read(record['task_id'], record['request_id'] + ':discord-intent')['values']['authorized']
        assert logs[0]['discord'] == 'pending'
        assert lab.state['received'] == []
    finally:
        lock.rollback()
        lock.close()
    # No Manager.start/recollection: recovery uses only the saved intent and report.
    restarted = NSparkLabManager(lab.config_path)
    assert restarted.discord_outbox.process_pending()[0]['status'] == 'sent'
    assert restarted.discord_outbox.process_pending() == []
    assert len(lab.state['received']) == 1


def test_standalone_collector_preserves_legacy_admission(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'legacy-collector', trusted=False)
    assert lab.manager._register_discord_experiment(record)['reason'] == 'untrusted_legacy_admission'
    with Store(lab.manager.factory_home) as store:
        collector = LabManager(store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox')
        collect_pending(store, manager=collector, notifier=lab.manager.discord, log=lambda _: None)
        assert store.read(record['task_id'], record['request_id'] + ':report')['values']['valid']
    restarted = NSparkLabManager(lab.config_path)
    assert restarted.discord_outbox.process_pending() == []
    assert lab.state['received'] == []


def test_collector_retries_if_intent_itself_cannot_be_persisted(notification_lab, tmp_path, monkeypatch):
    import sqlite3
    from jiuwenswarm.factory.store import NotFound
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'intent-write-failure')
    append = Store.append_observation

    def unavailable(store, task_id, observation):
        if observation['kind'] == 'lab_discord_intent':
            raise sqlite3.OperationalError('database is locked')
        return append(store, task_id, observation)

    with Store(lab.manager.factory_home) as store:
        collector = LabManager(store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox')
        with monkeypatch.context() as patch:
            patch.setattr(Store, 'append_observation', unavailable)
            collect_pending(store, manager=collector, notifier=lab.manager.discord, log=lambda _: None)
        with pytest.raises(NotFound):
            store.read(record['task_id'], record['request_id'] + ':report')
        collect_pending(store, manager=collector, notifier=lab.manager.discord, log=lambda _: None)
        assert store.read(record['task_id'], record['request_id'] + ':report')['values']['valid']
    assert lab.manager.discord_outbox.process_pending()[0]['status'] == 'sent'
    assert len(lab.state['received']) == 1


def test_stored_receipt_renders_complete_markdown(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'full-markdown')
    lab.manager._collect_experiment(record)
    assert lab.manager.discord_outbox.process_pending()[0]['status'] == 'sent'
    posted = lab.state['received'][0]
    _, attachment = _parse_multipart(posted['content_type'], posted['body'])
    markdown = attachment[1].decode('utf-8')
    with Store(lab.manager.factory_home) as store:
        envelope = json.loads(store.artifact_bytes(record['task_id'], record['request_id'] + ':report.json'))
    assert '## 4. Raw evidence, deviations and errors' in markdown
    assert 'Mailbox message' in markdown and envelope['id'] in markdown
    assert 'samples' in markdown


def test_explicit_notifications_deduplicate_per_destination(tmp_path):
    url1, server1, state1 = _start_mock_discord()
    url2, server2, state2 = _start_mock_discord()
    try:
        for url in (url1, url2):
            cfg = DiscordWebhookConfig.from_sources(webhook_url=url, allow_local=True, env={})
            notifier = DiscordReportNotifier(cfg, state_file=tmp_path / 'receipts.json')
            assert notifier.notify_report(_sample_collected(), task_id='t')['status'] == 'sent'
            assert notifier.notify_report(_sample_collected(), task_id='t')['status'] == 'already_sent'
        assert len(state1['received']) == len(state2['received']) == 1
    finally:
        for server in (server1, server2):
            server.shutdown()
            server.server_close()


def test_unbound_legacy_queue_is_not_assigned_to_current_channel(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_notification_report(lab, tmp_path, 'old-unbound-queue')
    with lab.manager.discord_outbox._connect() as db:
        db.execute('INSERT INTO notifications(task_id, request_id, context) VALUES (?, ?, ?)',
                   (record['task_id'], record['request_id'], '{}'))
    lab.manager._collect_experiment(record)
    assert lab.manager.discord_outbox.process_pending() == []
    assert lab.state['received'] == []


def _ready_forwarded_notification_report(lab, tmp_path, task_id):
    """Persist the gateway's custody shape without granting legacy-run authority."""
    manager = lab.manager
    with Store(manager.factory_home) as store:
        package_id, request_id = _make_contract_and_package(
            store, task_id, manager._mailbox('spark-01', 'factory'), tmp_path, lab_loop=True)
        package = json.loads(store.artifact_bytes(task_id, 'lab-package:' + package_id))
    _submit_fixture_report(RemoteMailbox(lab.mailbox_url, token='ltok'), request_id, tmp_path)
    record = dict(task_id=task_id, request_id=request_id, package_id=package_id,
                  package_sha256=hashlib.sha256(lab_mailbox.canonical(package).encode()).hexdigest(),
                  target_id='spark-01', published=True, _forwarded_notification_authorized=True)
    manager.req_custody[request_id] = record
    manager.req_to_target[request_id] = 'spark-01'
    manager._save_state()
    assert manager.runs == {}
    return record


@pytest.mark.parametrize('change', [
    None,
    {'_forwarded_notification_authorized': None},
    {'_forwarded_notification_authorized': False},
    {'_forwarded_notification_authorized': 1},
    {'_forwarded_notification_authorized': 'true'},
    {'published': False},
    {'published': 'true'},
    {'task_id': 'other-task'},
    {'request_id': 'other-request'},
    {'package_id': 'other-package'},
    {'package_sha256': '0' * 64},
])
def test_forwarded_admission_requires_persisted_exact_authority(notification_lab, tmp_path, change):
    from jiuwenswarm.factory.store import NotFound
    lab = notification_lab
    record = _ready_forwarded_notification_report(lab, tmp_path, 'forwarded-untrusted')
    task_id, request_id = record['task_id'], record['request_id']
    with Store(lab.manager.factory_home) as store:
        assert notification_authorized(store, task_id, request_id) is True
    if change is None:
        # Historical custody, even with a real sealed native package, grants no authority.
        record.pop('_forwarded_notification_authorized')
    else:
        record.update(change)
    lab.manager._save_state()
    with Store(lab.manager.factory_home) as store:
        assert notification_authorized(store, task_id, request_id) is False
        receipt = lab.manager.discord_outbox.register(task_id, request_id)
        assert receipt == {'status': 'skipped', 'reason': 'untrusted_legacy_admission'}
        with pytest.raises(NotFound):
            store.read(task_id, request_id + ':discord-intent')
    assert lab.manager.discord_outbox.status(task_id, request_id) is None
    assert lab.state['received'] == []


def test_forwarded_package_without_custody_is_not_legacy_authorized(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_forwarded_notification_report(lab, tmp_path, 'forwarded-no-custody')
    lab.manager.req_custody.clear()
    lab.manager._save_state()
    with Store(lab.manager.factory_home) as store:
        assert notification_authorized(store, record['task_id'], record['request_id']) is False
    assert lab.manager.discord_outbox.register(record['task_id'], record['request_id']) == {
        'status': 'skipped', 'reason': 'untrusted_legacy_admission'}
    assert lab.state['received'] == []


@pytest.mark.parametrize('entrypoint', ['collector', 'manager'])
def test_forwarded_native_intent_survives_report_commit_restart(
        notification_lab, tmp_path, monkeypatch, entrypoint):
    lab = notification_lab
    record = _ready_forwarded_notification_report(lab, tmp_path, 'forwarded-crash-' + entrypoint)
    task_id, request_id = record['task_id'], record['request_id']
    real_report = LabManager.report

    def commit_then_exit(*args, **kwargs):
        result = real_report(*args, **kwargs)
        assert result['state'] == 'reported' and result['valid']
        raise SystemExit('forwarded crash after report commit')

    # Both paths must register before ingesting the report; the native package
    # deliberately has factory.lab-loop and no manager.runs admission record.
    with monkeypatch.context() as patch:
        patch.setattr(LabManager, 'report', commit_then_exit)
        with pytest.raises(SystemExit, match='forwarded crash'):
            if entrypoint == 'manager':
                lab.manager._collect_forwarded_reports()
            else:
                with Store(lab.manager.factory_home) as store:
                    collect_pending(store, manager=LabManager(
                        store, lab.manager._mailbox('spark-01', 'factory'), route='mailbox'),
                        notifier=lab.manager.discord, log=lambda _: None)
    with Store(lab.manager.factory_home) as store:
        intent = store.read(task_id, request_id + ':discord-intent')['values']
        assert intent['authorized'] is True
        assert intent['delivery_key'] == lab.manager.discord.delivery_key
        assert store.read(task_id, request_id + ':report')['values']['valid']
    assert lab.manager.discord_outbox.status(task_id, request_id)['status'] == 'pending'
    assert lab.state['received'] == []
    restarted = NSparkLabManager(lab.config_path)
    try:
        assert restarted.discord_outbox.process_pending()[0]['status'] == 'sent'
        restarted._collect_forwarded_reports()
        assert restarted.req_custody[request_id]['forwarded_collection_complete'] is True
        assert restarted.discord_outbox.process_pending() == []
        assert len(lab.state['received']) == 1
        with Store(restarted.factory_home) as store:
            collect_pending(store, notifier=restarted.discord, log=lambda _: None)
            assert store._db.execute(
                "SELECT count(*) FROM observations WHERE kind='lab_discord_intent'"
            ).fetchone()[0] == 1
        assert restarted.discord_outbox.process_pending() == []
        assert len(lab.state['received']) == 1
    finally:
        restarted.close()


@pytest.mark.parametrize('reason', ['destination_policy_mismatch', 'untrusted_legacy_admission'])
def test_forwarded_registration_skip_is_recorded_and_retryable(notification_lab, tmp_path, monkeypatch, reason):
    from jiuwenswarm.factory.store import NotFound
    lab = notification_lab
    record = _ready_forwarded_notification_report(lab, tmp_path, 'forwarded-skip')
    calls = []

    def skipped(*args, **kwargs):
        calls.append(kwargs)
        return {'status': 'skipped', 'reason': reason}

    with monkeypatch.context() as patch:
        patch.setattr(lab.manager.discord_outbox, 'register', skipped)
        lab.manager._collect_forwarded_reports()
    assert calls and calls[0]['authorized'] is True
    assert record['forwarded_notification'] == {'status': 'skipped', 'reason': reason}
    assert record['forwarded_collection_complete'] is False
    assert record['forwarded_collection_error'] == reason
    with Store(lab.manager.factory_home) as store:
        with pytest.raises(NotFound):
            store.read(record['task_id'], record['request_id'] + ':report')
    persisted = json.loads((lab.manager.factory_home.parent / 'manager-runs.json').read_text())
    assert persisted['req_custody'][record['request_id']]['forwarded_collection_error'] == reason
    lab.manager._collect_forwarded_reports()
    assert record['forwarded_collection_complete'] is True
    assert 'forwarded_collection_error' not in record
    assert lab.manager.discord_outbox.process_pending()[0]['status'] == 'sent'
    assert len(lab.state['received']) == 1


def test_forwarded_exact_admission_is_not_shadowed_by_legacy_run(notification_lab, tmp_path):
    lab = notification_lab
    record = _ready_forwarded_notification_report(lab, tmp_path, 'forwarded-mixed-task')
    lab.manager.runs['legacy'] = dict(task_id=record['task_id'], request_id='legacy-other-request')
    lab.manager._save_state()
    with Store(lab.manager.factory_home) as store:
        assert notification_authorized(store, record['task_id'], record['request_id']) is True
    assert lab.manager.discord_outbox.register(record['task_id'], record['request_id'])['status'] == 'pending'
    record.pop('_forwarded_notification_authorized')
    lab.manager._save_state()
    with Store(lab.manager.factory_home) as store:
        assert notification_authorized(store, record['task_id'], record['request_id']) is False
