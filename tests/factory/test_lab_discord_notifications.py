"""Unit and local HTTP integration tests for Lab report Discord webhook notifications."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import types

import pytest

from lab_discord_fixture import _parse_multipart, _start_mock_discord

from deploy.lab_agent.lab_loop_manager import NSparkLabManager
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


def _make_contract_and_package(store: Store, task_id: str, mailbox, tmp_path: Path) -> tuple[str, str]:
    contract_doc = json.loads(STAR_CONTRACT.read_text(encoding='utf-8'))
    contract_doc['contract_id'] = f'discord-test-{task_id}'
    contract_doc['extensions'] = {}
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

        assert len(logs) == 1
        assert logs[0]['state'] == 'reported'
        assert logs[0]['discord'] == 'sent'
        assert len(state['received']) == 1
        payload, attachment = _parse_multipart(state['received'][0]['content_type'], state['received'][0]['body'])
        assert 'PASS' in payload['embeds'][0]['title']
        assert any(f['name'] == 'Key Metrics' and 'client_ttft_ms' in f['value'] for f in payload['embeds'][0]['fields'])
        assert attachment is not None
        assert attachment[0].startswith('lab-report-')
        assert b'client_ttft_ms' in attachment[1]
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
            '_instructions': {'auto_request_diagnosis': False},
        }
        manager.runs['labrun-pass01'] = dict(rec_pass)
        manager._collect_experiment(rec_pass)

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
        render_failed = manager.run('labrun-fail01')
        assert render_failed['state'] == 'reported'
        assert render_failed['report_valid'] is True
        assert render_failed['indexed_measurements'] > 0
        assert render_failed['discord_notification']['status'] == 'failed'
        assert 'SUPER_SECRET_TOKEN_XYZ' not in render_failed['discord_notification']['error']
        assert len(discord_state['received']) == 1
        manager._collect_experiment(rec_fail)

        stored_fail = manager.run('labrun-fail01')
        assert stored_fail['state'] == 'reported'
        assert stored_fail['report_valid'] is True
        assert stored_fail['indexed_measurements'] > 0
        assert stored_fail['discord_notification']['status'] == 'failed'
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
