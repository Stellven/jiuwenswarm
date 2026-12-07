"""Collect published Lab results independently of live Scheduler sessions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import time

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


def collect_pending(store, manager=None, log=print):
    manager = manager or LabManager(store)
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
            result = manager.report(task_id, request_id, expected_node_id=expected_node_id)
            if result['state'] not in TERMINAL:
                continue
            if result['state'] != 'reported':
                record_terminal(manager, task_id, values, result)
            log(dict(task_id=task_id, request_id=request_id, state=result['state'],
                     **({'node_id': expected_node_id} if expected_node_id else {})))
        except (FactoryError, MailboxError, OSError, ValueError, sqlite3.Error) as exc:
            log(dict(task_id=task_id, request_id=request_id, error=str(exc)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--home', type=Path)
    scope.add_argument('--scheduler-root', type=Path)
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error('--interval must be positive')
    while True:
        homes = [args.home] if args.home else sorted(args.scheduler_root.glob('*/factory.sqlite'))
        for path in homes:
            home = path if args.home else path.parent
            if (args.home or not home.is_symlink()) and (home / 'factory.sqlite').is_file():
                try:
                    with Store(home) as store:
                        collect_pending(store)
                except (OSError, sqlite3.Error) as exc:
                    print(dict(home=str(home), error=str(exc)), flush=True)
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
