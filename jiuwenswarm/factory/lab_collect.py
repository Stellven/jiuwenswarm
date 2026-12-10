"""Collect published Lab results independently of live Scheduler sessions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import time

from .lab_discord import DiscordReportNotifier, DiscordWebhookConfig, NOTIFY_MODES
from .lab_discord_outbox import DiscordNotificationOutbox
from .lab_mailbox import MailboxError, TERMINAL
from .lab_manager import LabManager
from .store import FactoryError, Store


def record_terminal(manager, task_id, receipt, result):
    request_id = result['request_id']
    obs_id = request_id + ':terminal'
    delivery = receipt.get('delivery')
    record = dict(
        kind='lab_delivery_blocker',
        values=dict(result, package_id=receipt['package_id'], delivery=delivery,
                    node_id=(delivery or {}).get('node_id'),
                    request_state=result['state'], blocker=result.get('note')),
        source_artifacts=['lab-package:' + receipt['package_id']],
        limitations='Lab ended this request without a report.')
    try:
        return manager._observation(task_id, obs_id, record)
    except ValueError:
        return manager.store._get('observations', task_id, obs_id)


def collect_pending(store, manager=None, log=print, notifier=None):
    manager = manager or LabManager(store)
    outbox = (notifier if isinstance(notifier, DiscordNotificationOutbox)
              else DiscordNotificationOutbox(notifier, store.home) if notifier is not None else None)
    pending = store._db.execute("""
        SELECT request.task_id, request."values"
        FROM observations AS request
        WHERE request.kind = 'lab_request'
          AND NOT EXISTS (
              SELECT 1 FROM observations AS result
              WHERE result.task_id = request.task_id
                AND result.obs_id IN (
                    json_extract(request."values", '$.request_id') || ':report',
                    json_extract(request."values", '$.request_id') || ':terminal'
                )
          )
        ORDER BY request.created, request.obs_id
    """).fetchall()
    for row in pending:
        task_id = row['task_id']
        values = json.loads(row['values'])
        request_id = values['request_id']
        expected_node_id = (values.get('delivery') or {}).get('node_id')
        try:
            # Persist intent before report() commits its observation. The worker can
            # recover after a crash in the gap between ingestion and this function returning.
            notification = outbox.register(task_id, request_id) if outbox and outbox.enabled else None
            if notification and notification['status'] == 'failed':
                # No durable intent exists yet (for example the report Store is
                # locked). Leave this request eligible for the next collection
                # pass instead of committing a report that can never be retried.
                log(dict(task_id=task_id, request_id=request_id, error=notification.get('error'),
                         discord='registration_pending'))
                continue
            result = manager.report(task_id, request_id, expected_node_id=expected_node_id)
            if result['state'] not in TERMINAL:
                continue
            entry = dict(task_id=task_id, request_id=request_id, state=result['state'])
            if expected_node_id:
                entry['node_id'] = expected_node_id
            if result['state'] != 'reported':
                record_terminal(manager, task_id, values, result)
                if outbox:
                    outbox.cancel(task_id, request_id)
            elif notification:
                entry['discord'] = notification['status']
                if notification.get('error'):
                    entry['discord_error'] = notification['error']
                outbox.wake()
            log(entry)
        except (FactoryError, MailboxError, OSError, ValueError, sqlite3.Error) as exc:
            log(dict(task_id=task_id, request_id=request_id, error=str(exc)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--home', type=Path)
    scope.add_argument('--scheduler-root', type=Path)
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--discord-webhook-file', type=Path, help='Private file containing a Discord webhook URL')
    parser.add_argument('--discord-notify-on', choices=NOTIFY_MODES, default=None)
    parser.add_argument('--no-discord-attach-markdown', action='store_true')
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error('--interval must be positive')
    discord_cfg = DiscordWebhookConfig.optional(
        webhook_file=args.discord_webhook_file,
        notify_on=args.discord_notify_on,
        attach_markdown=not args.no_discord_attach_markdown,
    )
    outboxes = {}
    try:
        while True:
            homes = [args.home] if args.home else sorted(args.scheduler_root.glob('*/factory.sqlite'))
            for path in homes:
                home = (path if args.home else path.parent).expanduser()
                if (args.home or not home.is_symlink()) and (home / 'factory.sqlite').is_file():
                    try:
                        with Store(home) as store:
                            outbox = None
                            if discord_cfg.enabled:
                                if home not in outboxes:
                                    notifier = DiscordReportNotifier(discord_cfg, state_file=home / 'discord-notifications.json')
                                    outboxes[home] = DiscordNotificationOutbox(notifier, home)
                                    if not args.once:
                                        outboxes[home].start()
                                outbox = outboxes[home]
                            collect_pending(store, notifier=outbox)
                    except (OSError, sqlite3.Error) as exc:
                        print(dict(home=str(home), error=str(exc)), flush=True)
            if args.once:
                # Finish collecting every home before a bounded delivery pass.
                # Failed or unfinished notifications remain durable for the next invocation.
                for outbox in outboxes.values():
                    try:
                        outbox.process_pending()
                    except (OSError, sqlite3.Error) as exc:
                        print(outbox._error(exc), flush=True)
                return
            time.sleep(args.interval)
    finally:
        for outbox in outboxes.values():
            outbox.close()


if __name__ == '__main__':
    main()
