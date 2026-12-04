import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { plannerApi } from './planner/plannerApi';
import { intentApi, schedulerApi } from './softwareFactoryApi';
import { factoryHref, factoryTaskHref } from './softwareFactoryNav';

type TaskRow = {
  id: string;
  name: string;
  created?: number;
  status: string;
  phase: 'intent' | 'plan' | 'scheduler';
};

export function SoftwareFactoryTaskList() {
  const { t } = useTranslation();
  const k = 'softwareFactory.taskView';
  const [rows, setRows] = useState<TaskRow[]>();
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const [intents, plans, scheduler] = await Promise.all([
          intentApi.runs(), plannerApi.runs(), schedulerApi.runs(),
        ]);
        const task = new Map(intents.runs.map((row) => [row.id, {
          id: row.id, name: row.request_id ?? row.contract_id ?? row.id,
          created: row.created ?? row.started, status: row.state, phase: 'intent',
        } as TaskRow]));
        const planned = new Set<string>();
        for (const row of plans.runs) {
          if (!row.intent_run_id || planned.has(row.intent_run_id)) continue;
          planned.add(row.intent_run_id);
          const linked = task.get(row.intent_run_id);
          if (linked) task.set(linked.id, { ...linked, status: row.state, phase: 'plan' });
        }
        const scheduled = new Set<string>();
        for (const row of scheduler.runs) {
          const id = row.source_intent_id ?? row.run_id;
          if (scheduled.has(id)) continue;
          scheduled.add(id);
          const linked = task.get(id);
          const status = row.controller_running ? 'running' : row.paused ? 'paused'
            : row.counts.delivered ? 'delivered' : 'scheduled';
          task.set(id, {
            id, name: row.task_id, created: linked?.created ?? row.created_at, status, phase: 'scheduler',
          });
        }
        if (!active) return;
        setRows([...task.values()].sort((a, b) => (b.created ?? 0) - (a.created ?? 0)));
        setError('');
      } catch (err) {
        if (active) setError(String(err instanceof Error ? err.message : err));
      }
    };
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 10000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  return (
    <div className="sf-studio" data-testid="sf-recent-tasks">
      <header className="sf-task-view-header">
        <div><h1>{t(`${k}.recent`)}</h1><small className="factory-muted">{t(`${k}.newest`)}</small></div>
        <a className="planner-btn is-primary" href={factoryHref('intent')}>{t(`${k}.new`)}</a>
      </header>
      <section className="sf-card sf-task-view-panel">
        {error && <p role="alert">{error}</p>}
        {!rows && !error && <p>{t(`${k}.loading`)}</p>}
        {rows && <ul className="sf-task-directory">{rows.map((row) => (
          <li key={row.id} data-testid="sf-recent-task">
            <a href={factoryTaskHref(row.id)}>{row.name}</a>
            <span>{t(`${k}.${row.phase}`)} · {t(`${k}.${row.status}`, { defaultValue: row.status })}</span>
            {row.created && <time dateTime={new Date(row.created * 1000).toISOString()} title={t(`${k}.created`)}>
              {new Date(row.created * 1000).toLocaleString(undefined, { timeZone: 'America/New_York', timeZoneName: 'short' })}
            </time>}
          </li>
        ))}</ul>}
      </section>
    </div>
  );
}
